"""Project discovery: structure, symbols, imports, dependencies and frameworks.

The scanner builds the map the rest of the SDK reasons over. Design constraints:

**It must be fast on large repositories.** Directory pruning happens during the
walk, so an excluded tree such as ``node_modules`` or ``.venv`` is never
descended into. Files are parsed in parallel across a thread pool —
:func:`ast.parse` releases the GIL for a meaningful fraction of its work, and the
job is I/O-bound on reads regardless.

**It must be incremental.** Every file carries a content digest. Callers cache
per-file results against that digest, so an unchanged file is never re-analysed
and never re-sent to a model. Editing one file invalidates exactly one entry.

**It must never crash on bad input.** A file with a syntax error, a decoding
problem, or hostile permissions yields a recorded error on that file and does not
stop the scan. Partial results are far more useful than an aborted run.
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from vibewithai.core.logging import get_logger
from vibewithai.exceptions import FileAccessError, ScannerError
from vibewithai.utils.fs import read_text

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from vibewithai.config import Config

__all__ = [
    "ClassInfo",
    "FunctionInfo",
    "ModuleInfo",
    "ProjectInfo",
    "scan_project",
    "symbol_index",
]

_log = get_logger(__name__)

#: Import name → framework label. Detected from declared dependencies first and
#: from actual imports second, because a dependency may be declared but unused.
_FRAMEWORK_MARKERS: Final[dict[str, str]] = {
    "fastapi": "FastAPI",
    "flask": "Flask",
    "django": "Django",
    "streamlit": "Streamlit",
    "starlette": "Starlette",
    "litestar": "Litestar",
    "aiohttp": "aiohttp",
    "tornado": "Tornado",
    "pyramid": "Pyramid",
    "sanic": "Sanic",
    "pandas": "Data Science",
    "numpy": "Data Science",
    "torch": "PyTorch",
    "tensorflow": "TensorFlow",
    "sklearn": "scikit-learn",
    "scikit-learn": "scikit-learn",
    "transformers": "Hugging Face",
    "langchain": "LangChain",
    "pytest": "pytest",
    "sqlalchemy": "SQLAlchemy",
    "pydantic": "Pydantic",
    "celery": "Celery",
    "typer": "Typer",
    "click": "Click",
}

#: Files whose presence reveals the dependency manager in use.
_DEPENDENCY_FILES: Final[tuple[str, ...]] = (
    "pyproject.toml",
    "requirements.txt",
    "requirements-dev.txt",
    "setup.py",
    "setup.cfg",
    "Pipfile",
    "poetry.lock",
    "uv.lock",
)

#: Matches a distribution name at the start of a requirement line.
_REQUIREMENT_NAME: Final = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")

#: Digest length retained per file. 128 bits is far beyond collision risk for
#: cache invalidation while keeping keys short.
_DIGEST_LENGTH: Final = 32


@dataclass(frozen=True, slots=True)
class FunctionInfo:
    """A function or method discovered in a module.

    Args:
        name: Function name.
        line: 1-indexed line where the definition starts.
        end_line: 1-indexed line where it ends.
        args: Parameter names, in order.
        is_async: Whether it is a coroutine function.
        decorators: Decorator names, as written.
        docstring: First line of the docstring, when present.
        complexity: Cyclomatic complexity, computed from the AST.
    """

    name: str
    line: int
    end_line: int
    args: tuple[str, ...] = ()
    is_async: bool = False
    decorators: tuple[str, ...] = ()
    docstring: str | None = None
    complexity: int = 1

    @property
    def length(self) -> int:
        """Number of source lines the definition spans."""
        return max(1, self.end_line - self.line + 1)

    @property
    def is_documented(self) -> bool:
        """Whether the function has a docstring."""
        return bool(self.docstring)

    @property
    def is_private(self) -> bool:
        """Whether the name marks it as internal (leading underscore, not dunder)."""
        return self.name.startswith("_") and not self.name.startswith("__")


@dataclass(frozen=True, slots=True)
class ClassInfo:
    """A class discovered in a module.

    Args:
        name: Class name.
        line: 1-indexed line where the definition starts.
        end_line: 1-indexed line where it ends.
        bases: Base class names, as written.
        methods: Methods defined directly on the class.
        docstring: First line of the docstring, when present.
        decorators: Decorator names, as written.
    """

    name: str
    line: int
    end_line: int
    bases: tuple[str, ...] = ()
    methods: tuple[FunctionInfo, ...] = ()
    docstring: str | None = None
    decorators: tuple[str, ...] = ()

    @property
    def is_documented(self) -> bool:
        """Whether the class has a docstring."""
        return bool(self.docstring)


@dataclass(frozen=True, slots=True)
class ModuleInfo:
    """A single Python source file and everything extracted from it.

    Args:
        path: Path relative to the project root, POSIX-style.
        absolute: Absolute path on disk.
        digest: Content hash, used for incremental caching.
        size: File size in bytes.
        lines: Total line count.
        imports: Fully-qualified names imported by this module.
        classes: Classes defined at module level.
        functions: Functions defined at module level.
        docstring: First line of the module docstring.
        error: Message describing why parsing failed, when it did.
    """

    path: str
    absolute: Path
    digest: str
    size: int
    lines: int
    imports: tuple[str, ...] = ()
    classes: tuple[ClassInfo, ...] = ()
    functions: tuple[FunctionInfo, ...] = ()
    docstring: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        """Whether the module parsed successfully."""
        return self.error is None

    @property
    def is_test(self) -> bool:
        """Whether this looks like a test module."""
        name = Path(self.path).name
        return name.startswith("test_") or name.endswith("_test.py") or "tests/" in self.path

    @property
    def is_init(self) -> bool:
        """Whether this is a package ``__init__.py``."""
        return Path(self.path).name == "__init__.py"

    @property
    def top_level_imports(self) -> set[str]:
        """Return the distinct top-level packages this module imports."""
        return {name.split(".")[0] for name in self.imports if name}

    @property
    def symbol_count(self) -> int:
        """Number of classes and functions defined at module level."""
        return len(self.classes) + len(self.functions)

    @property
    def max_complexity(self) -> int:
        """Highest cyclomatic complexity among all functions and methods."""
        scores = [f.complexity for f in self.functions]
        scores.extend(m.complexity for c in self.classes for m in c.methods)
        return max(scores, default=0)

    def to_dict(self) -> dict[str, Any]:
        """Return a compact JSON-serialisable summary."""
        return {
            "path": self.path,
            "lines": self.lines,
            "imports": list(self.imports),
            "classes": [c.name for c in self.classes],
            "functions": [f.name for f in self.functions],
            "error": self.error,
        }


@dataclass(slots=True)
class ProjectInfo:
    """The complete picture of a scanned project.

    Args:
        root: Absolute project root.
        modules: Every Python module found.
        dependencies: Declared third-party distributions.
        frameworks: Frameworks detected from dependencies and imports.
        packages: Importable package names found in the tree.
        entry_points: Likely application entry points.
        dependency_files: Dependency manifests present at the root.
        scan_time: Seconds the scan took.
        truncated: Whether the file cap stopped the scan early.
    """

    root: Path
    modules: list[ModuleInfo] = field(default_factory=list)
    dependencies: set[str] = field(default_factory=set)
    frameworks: set[str] = field(default_factory=set)
    packages: set[str] = field(default_factory=set)
    entry_points: list[str] = field(default_factory=list)
    dependency_files: list[str] = field(default_factory=list)
    scan_time: float = 0.0
    truncated: bool = False

    @property
    def total_lines(self) -> int:
        """Total lines across every module."""
        return sum(m.lines for m in self.modules)

    @property
    def total_files(self) -> int:
        """Number of modules found."""
        return len(self.modules)

    @property
    def source_modules(self) -> list[ModuleInfo]:
        """Modules that are not tests."""
        return [m for m in self.modules if not m.is_test]

    @property
    def test_modules(self) -> list[ModuleInfo]:
        """Modules that look like tests."""
        return [m for m in self.modules if m.is_test]

    @property
    def broken_modules(self) -> list[ModuleInfo]:
        """Modules that could not be parsed."""
        return [m for m in self.modules if not m.ok]

    @property
    def primary_framework(self) -> str | None:
        """The single most representative framework, for display."""
        for candidate in ("Django", "FastAPI", "Flask", "Streamlit", "Litestar", "Sanic"):
            if candidate in self.frameworks:
                return candidate
        return next(iter(sorted(self.frameworks)), None)

    @property
    def digest(self) -> str:
        """Aggregate digest over every module, for whole-project cache keys."""
        hasher = hashlib.blake2b(digest_size=16)
        for module in sorted(self.modules, key=lambda m: m.path):
            hasher.update(module.path.encode())
            hasher.update(module.digest.encode())
        return hasher.hexdigest()

    def module_for(self, path: Path | str) -> ModuleInfo | None:
        """Return the module at ``path``, accepting absolute or relative input.

        Args:
            path: Path to look up.

        Returns:
            The matching module, or ``None``.
        """
        candidate = Path(path)
        target = (
            candidate.resolve() if candidate.is_absolute() else (self.root / candidate).resolve()
        )
        for module in self.modules:
            if module.absolute == target:
                return module
        return None

    def importers_of(self, module_path: str) -> list[ModuleInfo]:
        """Return modules that import the module at ``module_path``.

        Used by the context builder to include callers of the code under review.

        Args:
            module_path: Project-relative path of the imported module.

        Returns:
            Modules whose imports reference it.
        """
        dotted = _dotted_name(module_path)
        if not dotted:
            return []
        tail = dotted.split(".")[-1]
        return [
            m
            for m in self.modules
            if m.path != module_path
            and any(imp in (dotted, tail) or imp.endswith(f".{tail}") for imp in m.imports)
        ]

    def metrics(self) -> dict[str, float]:
        """Return headline numbers for reports and dashboards."""
        documented = sum(
            1
            for m in self.modules
            for item in (*m.functions, *(x for c in m.classes for x in c.methods))
            if item.is_documented
        )
        total_symbols = sum(
            len(m.functions) + sum(len(c.methods) for c in m.classes) for m in self.modules
        )
        return {
            "files": float(self.total_files),
            "lines": float(self.total_lines),
            "test_files": float(len(self.test_modules)),
            "dependencies": float(len(self.dependencies)),
            "broken_files": float(len(self.broken_modules)),
            "documented_ratio": round(documented / total_symbols, 3) if total_symbols else 1.0,
            "max_complexity": float(max((m.max_complexity for m in self.modules), default=0)),
        }

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable summary, omitting per-module detail."""
        return {
            "root": str(self.root),
            "files": self.total_files,
            "lines": self.total_lines,
            "packages": sorted(self.packages),
            "frameworks": sorted(self.frameworks),
            "dependencies": sorted(self.dependencies),
            "entry_points": self.entry_points,
            "dependency_files": self.dependency_files,
            "scan_time": round(self.scan_time, 3),
            "truncated": self.truncated,
            "metrics": self.metrics(),
        }

    def __len__(self) -> int:
        """Return the number of modules."""
        return len(self.modules)

    def __iter__(self) -> Iterator[ModuleInfo]:
        """Iterate over modules."""
        return iter(self.modules)


# --------------------------------------------------------------------------- #
# Scanning
# --------------------------------------------------------------------------- #


def scan_project(
    root: Path | str | None = None,
    *,
    config: Config | None = None,
    paths: Sequence[Path | str] | None = None,
) -> ProjectInfo:
    """Discover a project's structure, symbols and dependencies.

    Args:
        root: Project root. Defaults to the configured or detected root.
        config: Configuration supplying exclusions, limits and worker count.
        paths: Restrict the scan to these files. Used for incremental runs
            driven by a git diff.

    Returns:
        A populated :class:`ProjectInfo`.

    Raises:
        ScannerError: If the root does not exist or is not a directory.

    Example:
        >>> info = scan_project(".")            # doctest: +SKIP
        >>> info.total_files > 0                # doctest: +SKIP
        True
    """
    import time

    if config is None:
        from vibewithai.config import get_active_config

        config = get_active_config()

    base = Path(root).expanduser().resolve() if root is not None else config.project_root
    if not base.exists():
        raise ScannerError(
            f"Project root {base} does not exist.",
            remediation="Check the path, or run the command from inside your project.",
            context={"root": str(base)},
        )
    if not base.is_dir():
        raise ScannerError(
            f"Project root {base} is not a directory.",
            remediation="Point --project-root at a directory.",
            context={"root": str(base)},
        )

    started = time.perf_counter()
    settings = config.analysis
    exclude = tuple(settings.exclude) + _gitignore_patterns(base)

    if paths is not None:
        targets = [Path(p) if Path(p).is_absolute() else base / p for p in paths]
        targets = [p for p in targets if p.is_file()]
        truncated = False
    else:
        targets, truncated = _collect_files(
            base, exclude, settings.max_files, follow_symlinks=settings.follow_symlinks
        )

    modules = _parse_all(targets, base, settings.max_file_size, settings.effective_workers)

    info = ProjectInfo(root=base, modules=modules, truncated=truncated)
    info.dependency_files = [name for name in _DEPENDENCY_FILES if (base / name).is_file()]
    info.dependencies = _read_dependencies(base)
    info.packages = _find_packages(modules)
    info.entry_points = _find_entry_points(base, modules)
    info.frameworks = _detect_frameworks(info.dependencies, modules)
    info.scan_time = time.perf_counter() - started

    _log.info(
        "project scanned",
        extra={
            "files": info.total_files,
            "lines": info.total_lines,
            "frameworks": sorted(info.frameworks),
            "seconds": round(info.scan_time, 3),
        },
    )
    return info


def _collect_files(
    base: Path,
    exclude: tuple[str, ...],
    max_files: int,
    *,
    follow_symlinks: bool,
) -> tuple[list[Path], bool]:
    """Walk ``base`` and return Python files, pruning excluded directories.

    Pruning happens by mutating ``dirnames`` in place, so an excluded tree is
    never descended into. That is what keeps the cost proportional to the files
    that matter rather than to repository size.

    Args:
        base: Directory to walk.
        exclude: Directory names and glob patterns to skip.
        max_files: Stop after this many files.
        follow_symlinks: Whether to descend into symlinked directories.

    Returns:
        The collected paths and whether the cap truncated the walk.
    """

    def excluded(name: str) -> bool:
        return any(fnmatch(name, pattern) for pattern in exclude)

    collected: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=follow_symlinks):
        dirnames[:] = sorted(d for d in dirnames if not excluded(d) and not d.startswith("."))
        for filename in sorted(filenames):
            if not filename.endswith(".py") or excluded(filename):
                continue
            candidate = Path(dirpath) / filename
            if not follow_symlinks and candidate.is_symlink():
                continue
            collected.append(candidate)
            if len(collected) >= max_files:
                _log.warning(
                    "file limit reached; scan is partial",
                    extra={"limit": max_files, "hint": "raise analysis.max_files"},
                )
                return collected, True
    return collected, False


def _gitignore_patterns(base: Path) -> tuple[str, ...]:
    """Read simple directory and glob patterns from ``.gitignore``.

    Only the straightforward subset is honoured — plain names, directory
    entries and globs. Negations and path-anchored rules are skipped rather than
    mis-implemented, since a wrong exclusion silently hides code from analysis.

    Args:
        base: Project root.

    Returns:
        Patterns suitable for :func:`fnmatch.fnmatch`.
    """
    target = base / ".gitignore"
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ()

    patterns: list[str] = []
    for line in raw.splitlines():
        entry = line.strip()
        if not entry or entry.startswith(("#", "!")) or "/" in entry.rstrip("/"):
            continue
        patterns.append(entry.rstrip("/"))
    return tuple(patterns)


def _parse_all(paths: Sequence[Path], base: Path, max_bytes: int, workers: int) -> list[ModuleInfo]:
    """Parse every file, in parallel, returning results in stable path order.

    Args:
        paths: Files to parse.
        base: Project root, for relative paths.
        max_bytes: Skip files larger than this.
        workers: Thread pool size.

    Returns:
        Parsed modules, sorted by path.
    """
    if not paths:
        return []
    if len(paths) == 1 or workers <= 1:
        modules = [_parse_file(path, base, max_bytes) for path in paths]
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vibe-scan") as pool:
            modules = list(pool.map(lambda p: _parse_file(p, base, max_bytes), paths))
    return sorted(modules, key=lambda m: m.path)


def _parse_file(path: Path, base: Path, max_bytes: int) -> ModuleInfo:
    """Read and parse one file, recording rather than raising on failure.

    Args:
        path: File to parse.
        base: Project root.
        max_bytes: Refuse files larger than this.

    Returns:
        A populated module, or one carrying an ``error`` when parsing failed.
    """
    relative = _relative(path, base)
    try:
        source = read_text(path, max_bytes=max_bytes)
    except FileAccessError as exc:
        return ModuleInfo(
            path=relative,
            absolute=path,
            digest="",
            size=0,
            lines=0,
            error=exc.context.get("reason", exc.message),
        )

    digest = hashlib.blake2b(source.encode("utf-8"), digest_size=16).hexdigest()[:_DIGEST_LENGTH]
    line_count = source.count("\n") + 1

    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        return ModuleInfo(
            path=relative,
            absolute=path,
            digest=digest,
            size=len(source),
            lines=line_count,
            error=f"syntax error at line {exc.lineno}: {exc.msg}",
        )
    except (ValueError, RecursionError) as exc:  # pragma: no cover - pathological input
        return ModuleInfo(
            path=relative,
            absolute=path,
            digest=digest,
            size=len(source),
            lines=line_count,
            error=f"could not parse: {exc}",
        )

    visitor = _ModuleVisitor()
    visitor.visit(tree)
    return ModuleInfo(
        path=relative,
        absolute=path,
        digest=digest,
        size=len(source),
        lines=line_count,
        imports=tuple(visitor.imports),
        classes=tuple(visitor.classes),
        functions=tuple(visitor.functions),
        docstring=_first_line(ast.get_docstring(tree)),
    )


def _relative(path: Path, base: Path) -> str:
    """Return ``path`` relative to ``base`` in POSIX form, or absolute if outside."""
    try:
        return path.resolve().relative_to(base).as_posix()
    except ValueError:
        return path.as_posix()


def _first_line(text: str | None) -> str | None:
    """Return the first non-empty line of a docstring, trimmed."""
    if not text:
        return None
    for line in text.strip().splitlines():
        if line.strip():
            return line.strip()[:200]
    return None


class _ModuleVisitor(ast.NodeVisitor):
    """Collects module-level imports, classes and functions in a single pass."""

    def __init__(self) -> None:
        self.imports: list[str] = []
        self.classes: list[ClassInfo] = []
        self.functions: list[FunctionInfo] = []
        self._depth = 0

    def visit_Import(self, node: ast.Import) -> None:
        """Record ``import x, y`` names."""
        self.imports.extend(alias.name for alias in node.names)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Record ``from x import y`` names, skipping relative imports."""
        if node.module and node.level == 0:
            self.imports.append(node.module)
        elif node.module:
            self.imports.append("." * node.level + node.module)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """Record a class and its directly defined methods."""
        if self._depth > 0:
            return  # nested classes are an implementation detail of their parent
        methods = tuple(
            _function_info(child)
            for child in node.body
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        )
        self.classes.append(
            ClassInfo(
                name=node.name,
                line=node.lineno,
                end_line=node.end_lineno or node.lineno,
                bases=tuple(_expr_name(b) for b in node.bases),
                methods=methods,
                docstring=_first_line(ast.get_docstring(node)),
                decorators=tuple(_expr_name(d) for d in node.decorator_list),
            )
        )

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Record a module-level function."""
        if self._depth == 0:
            self.functions.append(_function_info(node))

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Record a module-level coroutine function."""
        if self._depth == 0:
            self.functions.append(_function_info(node))


def _function_info(node: ast.FunctionDef | ast.AsyncFunctionDef) -> FunctionInfo:
    """Build a :class:`FunctionInfo` from a function definition node."""
    args = [a.arg for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs]
    if node.args.vararg:
        args.append(f"*{node.args.vararg.arg}")
    if node.args.kwarg:
        args.append(f"**{node.args.kwarg.arg}")
    return FunctionInfo(
        name=node.name,
        line=node.lineno,
        end_line=node.end_lineno or node.lineno,
        args=tuple(args),
        is_async=isinstance(node, ast.AsyncFunctionDef),
        decorators=tuple(_expr_name(d) for d in node.decorator_list),
        docstring=_first_line(ast.get_docstring(node)),
        complexity=_cyclomatic_complexity(node),
    )


def _cyclomatic_complexity(node: ast.AST) -> int:
    """Compute cyclomatic complexity for a function body.

    Counts decision points: branches, loops, exception handlers, boolean
    operators, comprehension filters, ``with`` items, ``assert`` and ternaries.
    Implemented here rather than delegated so complexity is always available,
    even when the optional ``radon`` backend is not installed.

    Args:
        node: Function definition node.

    Returns:
        Complexity, minimum ``1`` for a straight-line function.
    """
    score = 1
    for child in ast.walk(node):
        if isinstance(
            child, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.ExceptHandler, ast.Assert)
        ):
            score += 1
        elif isinstance(child, ast.BoolOp):
            score += len(child.values) - 1
        elif isinstance(child, ast.IfExp):
            score += 1
        elif isinstance(child, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            score += sum(1 + len(gen.ifs) for gen in child.generators)
        elif isinstance(child, ast.match_case):
            score += 1
    return score


def _expr_name(node: ast.expr) -> str:
    """Render a decorator or base-class expression back to a readable name."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_expr_name(node.value)}.{node.attr}"
    if isinstance(node, ast.Call):
        return _expr_name(node.func)
    if isinstance(node, ast.Subscript):
        return _expr_name(node.value)
    return type(node).__name__


# --------------------------------------------------------------------------- #
# Project metadata
# --------------------------------------------------------------------------- #


def _read_dependencies(base: Path) -> set[str]:
    """Collect declared third-party distributions from manifests.

    Args:
        base: Project root.

    Returns:
        Lower-cased distribution names.
    """
    found: set[str] = set()
    found |= _read_pyproject_dependencies(base / "pyproject.toml")
    for name in ("requirements.txt", "requirements-dev.txt"):
        found |= _read_requirements(base / name)
    return found


def _read_pyproject_dependencies(path: Path) -> set[str]:
    """Extract dependency names from ``[project]`` and Poetry tables."""
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return set()

    found: set[str] = set()
    project = data.get("project", {})
    if isinstance(project, dict):
        for entry in project.get("dependencies", []) or []:
            found |= _requirement_name(str(entry))
        optional = project.get("optional-dependencies", {})
        if isinstance(optional, dict):
            for group in optional.values():
                for entry in group or []:
                    found |= _requirement_name(str(entry))

    poetry = data.get("tool", {}).get("poetry", {})
    if isinstance(poetry, dict) and isinstance(poetry.get("dependencies"), dict):
        found |= {name.lower() for name in poetry["dependencies"] if name.lower() != "python"}
    return found


def _read_requirements(path: Path) -> set[str]:
    """Extract distribution names from a ``requirements.txt``-style file."""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return set()
    found: set[str] = set()
    for line in raw.splitlines():
        entry = line.strip()
        if not entry or entry.startswith(("#", "-")):
            continue
        found |= _requirement_name(entry)
    return found


def _requirement_name(requirement: str) -> set[str]:
    """Return the distribution name from a requirement specifier."""
    match = _REQUIREMENT_NAME.match(requirement.strip())
    return {match.group(1).lower()} if match else set()


def _find_packages(modules: Sequence[ModuleInfo]) -> set[str]:
    """Return the importable package names implied by ``__init__.py`` files."""
    packages: set[str] = set()
    for module in modules:
        if module.is_init:
            parent = Path(module.path).parent
            if parent.name and parent.name not in {".", ""}:
                packages.add(parent.name)
    return packages


def _find_entry_points(base: Path, modules: Sequence[ModuleInfo]) -> list[str]:
    """Identify likely application entry points.

    Looks for ``__main__.py``, conventional application filenames, and modules
    containing an ``if __name__ == "__main__"`` guard.

    Args:
        base: Project root.
        modules: Parsed modules.

    Returns:
        Sorted project-relative paths.
    """
    conventional = {"main.py", "app.py", "manage.py", "wsgi.py", "asgi.py", "__main__.py", "cli.py"}
    found = {m.path for m in modules if Path(m.path).name in conventional}

    for module in modules:
        if module.path in found or not module.ok:
            continue
        try:
            text = module.absolute.read_text(encoding="utf-8", errors="ignore")
        except OSError:  # pragma: no cover - file vanished mid-scan
            continue
        if '__name__ == "__main__"' in text or "__name__ == '__main__'" in text:
            found.add(module.path)

    scripts = _read_console_scripts(base / "pyproject.toml")
    return sorted(found | scripts)


def _read_console_scripts(path: Path) -> set[str]:
    """Return declared console-script targets from ``pyproject.toml``."""
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    scripts = data.get("project", {}).get("scripts", {})
    return {str(target) for target in scripts.values()} if isinstance(scripts, dict) else set()


def _detect_frameworks(dependencies: set[str], modules: Sequence[ModuleInfo]) -> set[str]:
    """Identify frameworks from declared dependencies and actual imports.

    Both sources are used because a dependency can be declared but unused, and a
    framework can be imported without appearing in a manifest.

    Args:
        dependencies: Declared distribution names.
        modules: Parsed modules.

    Returns:
        Framework display names.
    """
    found = {label for marker, label in _FRAMEWORK_MARKERS.items() if marker in dependencies}
    imported: set[str] = set()
    for module in modules:
        imported |= module.top_level_imports
    found |= {label for marker, label in _FRAMEWORK_MARKERS.items() if marker in imported}
    return found


def _dotted_name(module_path: str) -> str:
    """Convert a project-relative path to a dotted module name."""
    path = Path(module_path)
    if path.suffix != ".py":
        return ""
    parts = list(path.parts)
    if parts and parts[-1] == "__init__.py":
        parts.pop()
    else:
        parts[-1] = path.stem
    if parts and parts[0] == "src":
        parts.pop(0)
    return ".".join(parts)


def fingerprint(root: Path | str | None = None, *, config: Config | None = None) -> str:
    """Return a cheap identity for the project's current state.

    Built from paths, sizes and modification times — no file is read and no
    source is parsed. That makes it roughly an order of magnitude cheaper than a
    scan, which is what allows a cached artefact to be reused without first
    doing the work the cache was meant to avoid.

    It is deliberately weaker than :attr:`ProjectInfo.digest`: an edit that
    preserves both size and mtime goes unnoticed. That is an acceptable trade
    for a routing hint, and unacceptable for analysis results, which is why
    analysis keys on content digests instead.

    Args:
        root: Project root. Defaults to the configured root.
        config: Active configuration.

    Returns:
        A hex digest of the project's file metadata.
    """
    from vibewithai.config import get_active_config

    active = config or get_active_config()
    base = Path(root).expanduser().resolve() if root is not None else active.project_root
    exclude = tuple(active.analysis.exclude)

    hasher = hashlib.blake2b(digest_size=16)
    paths, _ = _collect_files(base, exclude, active.analysis.max_files, follow_symlinks=False)
    for path in paths:
        try:
            stat = path.stat()
        except OSError:  # pragma: no cover - file vanished mid-walk
            continue
        hasher.update(f"{path}:{stat.st_size}:{stat.st_mtime_ns}\x00".encode())
    return hasher.hexdigest()


def symbol_index(
    root: Path | str | None = None,
    *,
    config: Config | None = None,
) -> frozenset[str]:
    """Return the project's module, class and function names.

    Answers "does this question name something that exists here?" for the scope
    router, and gives the context builder a cheap relevance signal.

    Cached against :func:`fingerprint` rather than against the project digest,
    so a warm call never scans. Keying on the digest would require a scan to
    compute the key — the cache would cost exactly what it was meant to save.

    Args:
        root: Project root. Defaults to the configured root.
        config: Active configuration.

    Returns:
        Every top-level symbol name in the project, plus module stems and
        package names.

    Example:
        >>> "scan_project" in symbol_index(".")   # doctest: +SKIP
        True
    """
    from vibewithai.config import get_active_config

    active = config or get_active_config()
    store = None
    key = ""

    if active.cache.enabled:
        from vibewithai.config import cache_dir
        from vibewithai.core.cache import DiskCache, cache_key

        store = DiskCache(active.cache.directory or cache_dir(), default_ttl=active.cache.ttl)
        key = cache_key(fingerprint(root, config=active), namespace="symbols")
        cached = store.get(key)
        if isinstance(cached, list):
            return frozenset(str(name) for name in cached)

    project = scan_project(root, config=active)
    names: set[str] = set(project.packages)
    for module in project.modules:
        names.add(Path(module.path).stem)
        names.update(c.name for c in module.classes)
        names.update(f.name for f in module.functions)

    if store is not None:
        store.set(key, sorted(names))
    return frozenset(names)

"""Built-in analyzers that need no external tools.

These always run, because they depend only on the standard library's :mod:`ast`.
That matters: a user who installs the base package with no extras still gets
real, deterministic analysis rather than an empty report.

Three analyzers live here:

* :class:`AstAnalyzer` — correctness and maintainability patterns that the AST
  reveals unambiguously (mutable default arguments, bare ``except``, swallowed
  exceptions, excessive complexity, undocumented public API).
* :class:`SecretAnalyzer` — hard-coded credentials. Deliberately independent of
  Bandit so that secret detection is never silently absent.
* :class:`StructureAnalyzer` — project-level signals such as missing tests.
"""

from __future__ import annotations

import ast
import itertools
import re
from typing import TYPE_CHECKING, Final

from vibewithai.analysis.base import resolve_path
from vibewithai.core.logging import get_logger
from vibewithai.models import Finding, Severity, SourceLocation
from vibewithai.utils.fs import read_text

if TYPE_CHECKING:
    from vibewithai.config import Config
    from vibewithai.scanner import FunctionInfo, ModuleInfo, ProjectInfo

__all__ = ["AstAnalyzer", "SecretAnalyzer", "StructureAnalyzer"]

_log = get_logger(__name__)

#: Complexity above which a function is flagged. 10 is the conventional
#: threshold from McCabe's original paper and matches Ruff's default.
COMPLEXITY_THRESHOLD: Final = 10

#: Complexity above which a function is treated as seriously unmaintainable.
COMPLEXITY_CRITICAL: Final = 20

#: Function length above which the function is flagged as doing too much.
LENGTH_THRESHOLD: Final = 80

#: Argument count above which a signature is flagged.
ARGUMENT_THRESHOLD: Final = 7


class AstAnalyzer:
    """Detects correctness and maintainability issues from the AST.

    Every rule here is one where the AST gives an unambiguous answer, so
    confidence is always ``1.0``. Anything requiring judgement is left to the AI
    layer rather than guessed at here.
    """

    name = "ast"

    def available(self) -> bool:
        """Always available: depends only on the standard library."""
        return True

    def analyze(self, module: ModuleInfo, config: Config) -> list[Finding]:
        """Inspect ``module`` and return findings.

        Args:
            module: Parsed module.
            config: Active configuration.

        Returns:
            Findings, most useful first. A module that failed to parse yields a
            single high-severity syntax finding.
        """
        path = resolve_path(module, config.project_root)

        if not module.ok:
            return [
                Finding(
                    title="File could not be parsed",
                    detail=module.error or "unknown parse failure",
                    severity=Severity.HIGH,
                    location=SourceLocation(path=path),
                    rule_id="VW001",
                    source=self.name,
                    tags=("syntax",),
                )
            ]

        findings: list[Finding] = []
        findings.extend(self._check_symbols(module, path))
        findings.extend(self._check_source(module, path))
        return findings

    def _check_symbols(self, module: ModuleInfo, path: str) -> list[Finding]:
        """Check complexity, length, signature size and documentation."""
        findings: list[Finding] = []
        symbols: list[tuple[FunctionInfo, str | None]] = [(f, None) for f in module.functions]
        symbols += [(m, c.name) for c in module.classes for m in c.methods]

        for function, owner in symbols:
            qualified = f"{owner}.{function.name}" if owner else function.name
            location = SourceLocation(path=path, line=function.line, symbol=qualified)

            if function.complexity > COMPLEXITY_THRESHOLD:
                critical = function.complexity > COMPLEXITY_CRITICAL
                findings.append(
                    Finding(
                        title=f"`{qualified}` is too complex ({function.complexity})",
                        detail=(
                            f"Cyclomatic complexity is {function.complexity}, above the "
                            f"threshold of {COMPLEXITY_THRESHOLD}. Every branch is a path "
                            f"that needs its own test; extracting the independent parts "
                            f"makes both the code and its tests simpler."
                        ),
                        severity=Severity.HIGH if critical else Severity.MEDIUM,
                        location=location,
                        rule_id="VW010",
                        source=self.name,
                        tags=("complexity", "maintainability"),
                    )
                )

            if function.length > LENGTH_THRESHOLD:
                findings.append(
                    Finding(
                        title=f"`{qualified}` is {function.length} lines long",
                        detail=(
                            f"Functions longer than {LENGTH_THRESHOLD} lines usually have "
                            f"several responsibilities that could be named and separated."
                        ),
                        severity=Severity.LOW,
                        location=location,
                        rule_id="VW011",
                        source=self.name,
                        tags=("maintainability",),
                    )
                )

            visible_args = [a for a in function.args if a not in {"self", "cls"}]
            if len(visible_args) > ARGUMENT_THRESHOLD:
                findings.append(
                    Finding(
                        title=f"`{qualified}` takes {len(visible_args)} arguments",
                        detail=(
                            "Long parameter lists are hard to call correctly. Consider "
                            "grouping related parameters into a dataclass."
                        ),
                        severity=Severity.LOW,
                        location=location,
                        rule_id="VW012",
                        source=self.name,
                        tags=("api-design",),
                    )
                )

            if not function.is_documented and not function.is_private and not module.is_test:
                findings.append(
                    Finding(
                        title=f"`{qualified}` has no docstring",
                        detail="Public callables should document what they do, take and return.",
                        severity=Severity.INFO,
                        location=location,
                        rule_id="VW013",
                        source=self.name,
                        tags=("documentation",),
                    )
                )

        for klass in module.classes:
            if not klass.is_documented and not klass.name.startswith("_") and not module.is_test:
                findings.append(
                    Finding(
                        title=f"Class `{klass.name}` has no docstring",
                        detail="Public classes should document their purpose and usage.",
                        severity=Severity.INFO,
                        location=SourceLocation(path=path, line=klass.line, symbol=klass.name),
                        rule_id="VW014",
                        source=self.name,
                        tags=("documentation",),
                    )
                )
        return findings

    def _check_source(self, module: ModuleInfo, path: str) -> list[Finding]:
        """Re-parse the source to check node-level patterns.

        A second parse is cheap relative to the network calls it may avoid, and
        keeps :class:`~vibewithai.scanner.ModuleInfo` free of full AST objects
        (which would otherwise dominate memory on a large repository).
        """
        try:
            source = read_text(module.absolute)
            tree = ast.parse(source)
        except Exception:
            return []

        visitor = _PatternVisitor(path)
        visitor.visit(tree)
        return visitor.findings


class _PatternVisitor(ast.NodeVisitor):
    """Collects node-level anti-patterns in a single traversal."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.findings: list[Finding] = []

    def _at(self, node: ast.AST) -> SourceLocation:
        """Return a location for ``node``."""
        return SourceLocation(path=self.path, line=getattr(node, "lineno", None))

    def visit_ExceptHandler(self, handler: ast.ExceptHandler) -> None:
        """Flag bare ``except`` and silently swallowed exceptions."""
        if handler.type is None:
            self.findings.append(
                Finding(
                    title="Bare `except:` catches everything",
                    detail=(
                        "A bare except also catches KeyboardInterrupt and SystemExit, so "
                        "Ctrl-C stops working and shutdown hangs. Catch `Exception`, or "
                        "better, the specific errors you can actually handle."
                    ),
                    severity=Severity.MEDIUM,
                    location=self._at(handler),
                    rule_id="VW020",
                    source="ast",
                    fix="except Exception:",
                    tags=("correctness", "error-handling"),
                )
            )

        body = handler.body
        if len(body) == 1 and isinstance(body[0], ast.Pass):
            self.findings.append(
                Finding(
                    title="Exception is silently swallowed",
                    detail=(
                        "An `except: pass` hides failures at the exact moment you need to "
                        "know about them. Log the error, or use `contextlib.suppress` to "
                        "make the suppression explicit and intentional."
                    ),
                    severity=Severity.MEDIUM,
                    location=self._at(handler),
                    rule_id="VW021",
                    source="ast",
                    tags=("correctness", "error-handling"),
                )
            )
        self.generic_visit(handler)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Check for mutable default arguments."""
        self._check_mutable_defaults(node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Check for mutable default arguments."""
        self._check_mutable_defaults(node)
        self.generic_visit(node)

    def _check_mutable_defaults(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """Flag ``def f(x=[])`` and friends."""
        for default in [*node.args.defaults, *(d for d in node.args.kw_defaults if d)]:
            if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                kind = type(default).__name__.lower()
                self.findings.append(
                    Finding(
                        title=f"Mutable {kind} default in `{node.name}`",
                        detail=(
                            "Default arguments are evaluated once, at definition time, so "
                            "this object is shared by every call. Mutating it leaks state "
                            "between calls. Use `None` and create the value inside."
                        ),
                        severity=Severity.HIGH,
                        location=self._at(default),
                        rule_id="VW022",
                        source="ast",
                        fix=(
                            f"def {node.name}(..., arg: ... | None = None) -> ...:\n"
                            f"    arg = arg if arg is not None else {kind}()"
                        ),
                        tags=("correctness", "bug-risk"),
                    )
                )

    def visit_Compare(self, node: ast.Compare) -> None:
        """Flag identity comparison against a literal."""
        for op, comparator in zip(node.ops, node.comparators, strict=False):
            if isinstance(op, (ast.Is, ast.IsNot)) and isinstance(comparator, ast.Constant):
                if comparator.value is None or isinstance(comparator.value, bool):
                    continue  # `is None` and `is True` are correct
                self.findings.append(
                    Finding(
                        title="Identity comparison with a literal",
                        detail=(
                            "`is` compares object identity, which is not guaranteed for "
                            "literals and varies between interpreters and versions. Use `==`."
                        ),
                        severity=Severity.MEDIUM,
                        location=self._at(node),
                        rule_id="VW023",
                        source="ast",
                        tags=("correctness", "bug-risk"),
                    )
                )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        """Flag dangerous dynamic execution and unsafe subprocess use."""
        name = _call_name(node.func)
        if name in {"eval", "exec"}:
            self.findings.append(
                Finding(
                    title=f"Use of `{name}()`",
                    detail=(
                        f"`{name}` executes arbitrary code. If any part of the input can be "
                        f"influenced by a user, this is remote code execution. Use a parser, "
                        f"`ast.literal_eval`, or an explicit dispatch table."
                    ),
                    severity=Severity.HIGH,
                    location=self._at(node),
                    rule_id="VW030",
                    source="ast",
                    tags=("security",),
                )
            )
        elif name in {"subprocess.run", "subprocess.call", "subprocess.Popen", "os.system"}:
            shell_true = any(
                kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                for kw in node.keywords
            )
            if shell_true or name == "os.system":
                self.findings.append(
                    Finding(
                        title=f"Shell execution via `{name}`",
                        detail=(
                            "Running a command through the shell makes it vulnerable to "
                            "injection when any argument is dynamic. Pass a list of "
                            "arguments and leave `shell=False`."
                        ),
                        severity=Severity.HIGH,
                        location=self._at(node),
                        rule_id="VW031",
                        source="ast",
                        tags=("security", "injection"),
                    )
                )
        self.generic_visit(node)


def _call_name(node: ast.expr) -> str:
    """Render a call target as a dotted name."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_call_name(node.value)}.{node.attr}"
    return ""


# --------------------------------------------------------------------------- #
# Secrets
# --------------------------------------------------------------------------- #

#: Credential shapes worth flagging in source. Kept independent of Bandit so
#: that secret detection is guaranteed present even in a bare install.
_SECRET_PATTERNS: Final[tuple[tuple[str, str, Severity], ...]] = (
    (r"sk-(?:proj-|ant-)?[A-Za-z0-9_\-]{20,}", "AI provider API key", Severity.CRITICAL),
    (r"AIza[0-9A-Za-z_\-]{30,}", "Google API key", Severity.CRITICAL),
    (r"github_pat_[A-Za-z0-9_]{20,}", "GitHub fine-grained token", Severity.CRITICAL),
    (r"gh[pousr]_[A-Za-z0-9]{20,}", "GitHub token", Severity.CRITICAL),
    (r"xai-[A-Za-z0-9]{20,}", "xAI API key", Severity.CRITICAL),
    (r"hf_[A-Za-z0-9]{20,}", "Hugging Face token", Severity.CRITICAL),
    (r"gsk_[A-Za-z0-9]{20,}", "Groq API key", Severity.CRITICAL),
    (r"fw_[A-Za-z0-9]{20,}", "Fireworks API key", Severity.CRITICAL),
    (r"pplx-[A-Za-z0-9]{20,}", "Perplexity API key", Severity.CRITICAL),
    (r"AKIA[0-9A-Z]{16}", "AWS access key id", Severity.CRITICAL),
    (r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----", "Private key", Severity.CRITICAL),
    (
        r"(?i)\b(?:password|passwd|secret|api_key|apikey|token)\s*=\s*['\"][^'\"\s]{8,}['\"]",
        "Hard-coded credential",
        Severity.HIGH,
    ),
)

#: Values that look like credentials but are obviously not real.
_PLACEHOLDER = re.compile(
    r"(?i)(xxx|placeholder|example|your[-_]?|dummy|sample|test|fake|changeme|redacted|<.*>|\.\.\.)"
)

#: Shannon entropy below which a token is treated as illustrative rather than
#: real. Genuine keys are random and score above ~3.5 bits/char; hand-typed
#: fillers such as `abcdefghijklmnop` or `aaaabbbbcccc` score far lower.
_MIN_ENTROPY: Final = 3.2

#: Runs this long of consecutive alphabet characters mark a hand-typed filler.
_SEQUENTIAL_RUN: Final = 6

#: Inline comments that suppress a secret finding on the line they appear on.
#: Documentation, tests and error messages legitimately contain key-shaped text
#: that no heuristic can distinguish from the real thing, so the author is given
#: an explicit, greppable way to say "this one is fine".
_ALLOWLIST_MARKERS: Final[tuple[str, ...]] = (
    "pragma: allowlist secret",
    "noqa: VW040",
    "vibewithai: allow-secret",
)


def _shannon_entropy(value: str) -> float:
    """Return the Shannon entropy of ``value`` in bits per character.

    Args:
        value: The candidate secret.

    Returns:
        Entropy, or ``0.0`` for an empty string.
    """
    if not value:
        return 0.0
    from collections import Counter
    from math import log2

    length = len(value)
    return -sum((count / length) * log2(count / length) for count in Counter(value).values())


def _has_sequential_run(value: str) -> bool:
    """Return whether ``value`` contains a long run of consecutive characters.

    ``abcdefgh`` and ``12345678`` are what people type when inventing a fake
    key; real credentials effectively never contain such a run.
    """
    run = 1
    for previous, current in itertools.pairwise(value):
        run = run + 1 if ord(current) - ord(previous) == 1 else 1
        if run >= _SEQUENTIAL_RUN:
            return True
    return False


def _is_illustrative(snippet: str) -> bool:
    """Return whether a credential-shaped string is plainly an example.

    Documentation, tests and error messages legitimately contain key-shaped
    text. Flagging those trains users to ignore the check, which is worse than
    the occasional miss — so three independent signals are used: a placeholder
    word, a long sequential run, and low entropy.

    Args:
        snippet: The matched text.

    Returns:
        ``True`` when the value should not be reported.
    """
    if _PLACEHOLDER.search(snippet):
        return True
    # Measure only the random-looking portion, not the vendor prefix.
    body = re.sub(r"^(sk-(?:proj-|ant-)?|AIza|gh[pousr]_|xai-|hf_|AKIA)", "", snippet)
    return _has_sequential_run(body) or _shannon_entropy(body) < _MIN_ENTROPY


def _is_allowlisted(lines: list[str], line: int) -> bool:
    """Return whether the author explicitly allowed a secret on this line.

    Args:
        lines: Source split into lines.
        line: 1-indexed line the match starts on.

    Returns:
        ``True`` if an allowlist marker appears on that line or the one above.
    """
    for index in (line - 1, line - 2):
        if 0 <= index < len(lines):
            text = lines[index]
            if any(marker in text for marker in _ALLOWLIST_MARKERS):
                return True
    return False


class SecretAnalyzer:
    """Detects credentials committed into source code."""

    name = "secrets"

    def available(self) -> bool:
        """Always available."""
        return True

    def analyze(self, module: ModuleInfo, config: Config) -> list[Finding]:
        """Scan ``module`` for credential-shaped literals.

        Three layers keep the signal high. Obvious placeholders and low-entropy
        fillers are excluded automatically, and anything left can be suppressed
        with an inline ``# pragma: allowlist secret`` comment. Flagging
        documentation examples trains users to ignore the check, which is worse
        than an occasional miss.

        Args:
            module: Parsed module.
            config: Active configuration.

        Returns:
            One finding per detected secret.
        """
        if not module.ok:
            return []
        path = resolve_path(module, config.project_root)
        try:
            source = read_text(module.absolute)
        except Exception:
            return []

        lines = source.splitlines()
        findings: list[Finding] = []
        matched_ranges: list[tuple[int, int]] = []
        for pattern, label, severity in _SECRET_PATTERNS:
            for match in re.finditer(pattern, source):
                if any(
                    start < match.end() and match.start() < end for start, end in matched_ranges
                ):
                    continue
                snippet = match.group(0)
                if _is_illustrative(snippet):
                    continue
                line = source.count("\n", 0, match.start()) + 1
                if _is_allowlisted(lines, line):
                    continue
                matched_ranges.append((match.start(), match.end()))
                findings.append(
                    Finding(
                        title=f"{label} committed in source",
                        detail=(
                            "A credential in version control must be treated as compromised, "
                            "even after removal — git history keeps it. Revoke and rotate the "
                            "key, then load it from an environment variable instead."
                        ),
                        severity=severity,
                        location=SourceLocation(path=path, line=line),
                        rule_id="VW040",
                        source=self.name,
                        tags=("security", "secrets"),
                    )
                )
        return findings


class StructureAnalyzer:
    """Project-level checks that no single module can answer.

    Args:
        project: The scanned project, needed for cross-module reasoning.
    """

    name = "structure"

    def __init__(self, project: ProjectInfo | None = None) -> None:
        self.project = project

    def available(self) -> bool:
        """Available whenever a scanned project was supplied."""
        return self.project is not None

    def analyze(self, module: ModuleInfo, config: Config) -> list[Finding]:  # noqa: ARG002
        """Return no per-module findings; this analyzer works project-wide.

        Returns:
            An empty list. Use :meth:`analyze_project` instead.
        """
        return []

    def analyze_project(self, project: ProjectInfo) -> list[Finding]:
        """Return findings about the project as a whole.

        Args:
            project: The scanned project.

        Returns:
            Findings about test coverage breadth, packaging and documentation.
        """
        findings: list[Finding] = []

        if project.source_modules and not project.test_modules:
            findings.append(
                Finding(
                    title="Project has no tests",
                    detail=(
                        f"{len(project.source_modules)} source files and no test files were "
                        f"found. Without tests, every change is a guess about whether "
                        f"anything broke."
                    ),
                    severity=Severity.HIGH,
                    rule_id="VW050",
                    source=self.name,
                    tags=("testing",),
                )
            )
        elif project.test_modules:
            ratio = len(project.test_modules) / max(1, len(project.source_modules))
            low_ratio = 0.15
            if ratio < low_ratio:
                findings.append(
                    Finding(
                        title="Very few test files relative to source",
                        detail=(
                            f"{len(project.test_modules)} test files cover "
                            f"{len(project.source_modules)} source files. Large parts of the "
                            f"codebase are likely untested."
                        ),
                        severity=Severity.MEDIUM,
                        rule_id="VW051",
                        source=self.name,
                        tags=("testing",),
                    )
                )

        if not project.dependency_files:
            findings.append(
                Finding(
                    title="No dependency manifest found",
                    detail=(
                        "Without a pyproject.toml or requirements.txt, the project cannot be "
                        "installed reproducibly by anyone else."
                    ),
                    severity=Severity.MEDIUM,
                    rule_id="VW052",
                    source=self.name,
                    tags=("packaging",),
                )
            )

        if not any(
            (project.root / name).exists() for name in ("README.md", "README.rst", "README.txt")
        ):
            findings.append(
                Finding(
                    title="No README",
                    detail="A README is the first thing a new contributor or user looks for.",
                    severity=Severity.LOW,
                    rule_id="VW053",
                    source=self.name,
                    tags=("documentation",),
                )
            )

        for module in project.broken_modules:
            findings.append(
                Finding(
                    title=f"`{module.path}` does not parse",
                    detail=module.error or "unknown parse failure",
                    severity=Severity.HIGH,
                    location=SourceLocation(path=module.path),
                    rule_id="VW054",
                    source=self.name,
                    tags=("syntax",),
                )
            )
        return findings

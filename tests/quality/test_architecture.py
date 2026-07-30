"""Tests that enforce the layering docs/architecture.md describes.

A layering rule stated only in prose is a rule until the first Friday afternoon.
These read the import graph from the source and fail on an upward edge, so the
dependency direction is a property of the build rather than of everyone's memory.

The rule: a module may import from its own layer or any layer below it, never
above. When a lower layer needs behaviour from a higher one, the dependency is
inverted with a `Protocol` — which is why `Cache`, `Provider`, `Analyzer` and
`EventSink` exist as protocols rather than base classes.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path

import pytest

from tests.conftest import SRC_ROOT as SRC

#: Layer number per top-level module or package. Lower numbers are deeper: a
#: module may import from its own number or lower, never higher.
LAYERS: dict[str, int] = {
    # 0 — vocabulary. No internal dependencies at all, which is what lets every
    # other layer raise and return without risking a cycle.
    "exceptions": 0,
    "models": 0,
    "capabilities": 0,
    "__about__": 0,
    # 1 — process-wide primitives. `events` sits here rather than with the
    # domain modules because it depends on nothing but logging: it carries
    # events, it does not know what any of them mean.
    "core": 1,
    "utils": 1,
    "events": 1,
    # 2 — resolved settings and credentials.
    "config": 2,
    # 3 — the domain: what a task is, what the project contains, who answers.
    "prompts": 3,
    "scanner": 3,
    "analysis": 3,
    "providers": 3,
    "routing": 3,
    "context": 3,
    "auth": 3,
    # 4 — orchestration and presentation.
    "commands": 4,
    "session": 4,
    "reports": 4,
    "diagnostics": 4,
    "plugins": 4,
    # 5 — the outermost shell, which nothing may import.
    "cli": 5,
}

#: Modules deliberately exempt, with the reason. Kept explicit so an exemption
#: is a decision someone made rather than a gap in the rule.
EXEMPT: dict[tuple[str, str], str] = {
    # The credential store must know which providers exist and what their key
    # prefixes look like, to detect a pasted key and to name the right
    # environment variable. That catalogue is a static table with no behaviour,
    # and the import is function-local.
    ("config", "providers"): "the credential store reads the provider catalogue",
    # Discovery has to happen before the first analysis and must not happen at
    # import. The alternative — a hook registry in a lower layer — buys purity
    # at the cost of indirection nobody reading the code would thank us for.
    # The import is function-local, so no cycle exists.
    ("analysis", "plugins"): "analysis triggers one-time plugin discovery",
}


def _imports(path: Path, *, eager_only: bool = False) -> set[str]:
    """Return the top-level vibewithai modules ``path`` imports.

    Args:
        path: The module to read.
        eager_only: Consider only module-level imports. A deferred import
            (inside a function, or under ``TYPE_CHECKING``) cannot participate
            in an import cycle, which is why the library uses them so heavily.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = tree.body if eager_only else list(ast.walk(tree))
    found: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module:
            module = node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("vibewithai."):
                    found.add(alias.name.split(".")[1])
            continue
        else:
            continue
        if module.startswith("vibewithai."):
            found.add(module.split(".")[1])
    return found


def _layer_of(path: Path) -> tuple[str, int] | None:
    """Return the ``(name, layer)`` of the module at ``path``."""
    relative = path.relative_to(SRC)
    top = relative.parts[0]
    name = top[:-3] if top.endswith(".py") else top
    if name == "__init__":
        return None
    layer = LAYERS.get(name)
    return (name, layer) if layer is not None else None


def _edges(*, eager_only: bool = False) -> list[tuple[str, str, Path]]:
    """Return every ``(importer, imported, file)`` edge in the package."""
    found = []
    for path in sorted(SRC.rglob("*.py")):
        here = _layer_of(path)
        if here is None:
            continue
        for imported in _imports(path, eager_only=eager_only):
            if imported != here[0] and imported in LAYERS:
                found.append((here[0], imported, path))
    return found


class TestLayering:
    def test_every_module_is_assigned_a_layer(self):
        # An unassigned module is invisible to every rule below it, so the map
        # has to stay complete for the rest of this file to mean anything.
        unassigned = set()
        for path in sorted(SRC.rglob("*.py")):
            top = path.relative_to(SRC).parts[0]
            name = top[:-3] if top.endswith(".py") else top
            if name not in LAYERS and name != "__init__":
                unassigned.add(name)
        assert not unassigned, f"add these to LAYERS in this file: {sorted(unassigned)}"

    def test_no_module_imports_from_a_higher_layer(self):
        violations = [
            f"{path.relative_to(SRC)}: {importer}(L{LAYERS[importer]}) "
            f"-> {imported}(L{LAYERS[imported]})"
            for importer, imported, path in _edges()
            if LAYERS[imported] > LAYERS[importer] and (importer, imported) not in EXEMPT
        ]
        assert not violations, (
            "upward imports break the dependency direction. Invert with a "
            "Protocol instead:\n  " + "\n  ".join(violations)
        )

    def test_the_vocabulary_layer_depends_on_nothing(self):
        # `exceptions` and `models` are imported by everything. A dependency
        # here would make every other module's import graph a cycle risk.
        for importer, imported, path in _edges():
            if LAYERS[importer] == 0:
                assert LAYERS[imported] == 0, f"{path.relative_to(SRC)} imports {imported}"

    def test_nothing_imports_the_cli(self):
        # The CLI is a renderer over the SDK. Anything importing it would be
        # putting presentation into the library.
        importers = {i for i, imported, _ in _edges() if imported == "cli"}
        assert not importers, f"these import the CLI: {sorted(importers)}"

    def test_every_exemption_is_still_needed(self):
        # An exemption that no longer applies is a hole nobody is watching.
        actual = {(i, j) for i, j, _ in _edges() if LAYERS[j] > LAYERS[i]}
        stale = set(EXEMPT) - actual
        assert not stale, f"remove these stale exemptions: {sorted(stale)}"


class TestModuleSize:
    #: Beyond this, a module is usually doing more than one thing. Not a hard
    #: law — `scanner` and `models` are genuinely single-purpose and long — but
    #: crossing it should be a decision rather than an accident.
    LIMIT = 1000

    def test_no_module_grows_past_the_limit_unnoticed(self):
        allowed = {
            # One cohesive job each, and splitting them would scatter a single
            # narrative across files without reducing what a reader must hold.
            "scanner.py": 1100,
            "engine.py": 950,
            "api.py": 1050,
        }
        oversized = []
        for path in sorted(SRC.rglob("*.py")):
            lines = len(path.read_text(encoding="utf-8").splitlines())
            limit = allowed.get(path.name, self.LIMIT)
            if lines > limit:
                oversized.append(f"{path.relative_to(SRC)}: {lines} lines (limit {limit})")
        assert not oversized, "\n  ".join(["consider splitting:", *oversized])


class TestPackageShape:
    @pytest.mark.parametrize(
        "package",
        ["analysis", "commands", "config", "core", "providers", "reports", "utils", "cli"],
    )
    def test_every_package_has_an_init_that_states_its_purpose(self, package):
        init = SRC / package / "__init__.py"
        assert init.exists(), f"{package} is a package without an __init__.py"
        tree = ast.parse(init.read_text(encoding="utf-8"))
        assert ast.get_docstring(tree), f"{package}/__init__.py has no module docstring"

    def test_every_module_has_a_docstring(self):
        missing = [
            str(path.relative_to(SRC))
            for path in sorted(SRC.rglob("*.py"))
            if not ast.get_docstring(ast.parse(path.read_text(encoding="utf-8")))
        ]
        assert not missing, missing

    def test_public_modules_declare_what_they_export(self):
        # `__all__` is what separates the supported surface from an
        # implementation detail somebody imported once and now depends on.
        missing = []
        for path in sorted(SRC.rglob("*.py")):
            if path.name.startswith("_") and path.name != "__init__.py":
                continue
            source = path.read_text(encoding="utf-8")
            if "__all__" not in source:
                missing.append(str(path.relative_to(SRC)))
        assert not missing, f"these lack __all__: {missing}"


class TestImportGraphHealth:
    def test_no_two_modules_import_each_other_eagerly(self):
        # Only eager imports can deadlock at import time. Two modules that
        # reference each other from inside functions — a session runs commands,
        # and `chat()` returns a session — are a legitimate mutual dependency.
        graph: dict[str, set[str]] = defaultdict(set)
        for importer, imported, _ in _edges(eager_only=True):
            graph[importer].add(imported)
        cycles = {
            tuple(sorted((a, b)))
            for a, targets in graph.items()
            for b in targets
            if a in graph.get(b, set())
        }
        assert not cycles, f"mutual imports: {sorted(cycles)}"


class TestRepositoryLayout:
    """The repository shape, pinned so it does not drift back."""

    def test_the_test_tree_mirrors_the_source_tree(self):
        # Every source package has somewhere obvious for its tests to live. When
        # it does not, tests accumulate in one flat directory and nobody can
        # tell what is covered.
        from tests.conftest import REPO_ROOT

        source_packages = {p.name for p in SRC.iterdir() if p.is_dir() and p.name != "__pycache__"}
        test_packages = {
            p.name
            for p in (REPO_ROOT / "tests" / "unit").iterdir()
            if p.is_dir() and p.name != "__pycache__"
        }
        assert (
            source_packages <= test_packages
        ), f"source packages without a test package: {sorted(source_packages - test_packages)}"

    def test_every_test_package_explains_itself(self):
        from tests.conftest import REPO_ROOT

        missing = [
            str(init.relative_to(REPO_ROOT))
            for init in (REPO_ROOT / "tests").rglob("__init__.py")
            if not ast.get_docstring(ast.parse(init.read_text(encoding="utf-8")))
        ]
        assert not missing, missing

    def test_the_root_stays_uncluttered(self):
        # A root with twenty files buries the four that matter. Community health
        # files belong in .github/, guides in docs/.
        from tests.conftest import REPO_ROOT

        allowed = {
            "README.md",  # the front door
            "LICENSE",  # required at root by convention and by tooling
            "CHANGELOG.md",  # linked from the package metadata
            "SECURITY.md",  # GitHub reads it here for the advisory UI
            "MANIFEST.in",
            "Makefile",
            "pyproject.toml",
        }
        present = {
            p.name for p in REPO_ROOT.iterdir() if p.is_file() and not p.name.startswith(".")
        }
        assert present <= allowed, f"move these out of the root: {sorted(present - allowed)}"

    def test_every_decision_record_is_numbered_and_indexed(self):
        from tests.conftest import REPO_ROOT

        adr = REPO_ROOT / "docs" / "architecture" / "adr"
        records = sorted(p for p in adr.glob("*.md") if p.name != "README.md")
        assert records, "no decision records found"

        index = (adr / "README.md").read_text(encoding="utf-8")
        unindexed = [r.name for r in records if r.name not in index]
        assert not unindexed, f"not listed in the ADR index: {unindexed}"

        numbers = [int(r.name[:4]) for r in records]
        assert numbers == sorted(numbers)
        assert len(set(numbers)) == len(numbers), "duplicate ADR numbers"

    def test_every_decision_record_states_its_status(self):
        # A record without a status cannot be superseded, which is the whole
        # reason they are separate files.
        from tests.conftest import REPO_ROOT

        adr = REPO_ROOT / "docs" / "architecture" / "adr"
        missing = [
            p.name
            for p in adr.glob("*.md")
            if p.name != "README.md" and "**Status:**" not in p.read_text(encoding="utf-8")
        ]
        assert not missing, missing


class TestRenderedOutputAssertions:
    """Guards against asserting on text `rich` is free to repaint.

    Three separate bugs in this project came from treating rendered terminal
    output as a string: square brackets deleted as style tags, a path wrapped
    mid-word, and an option name split across escape sequences because colour
    was on. The last one blocked a release and was invisible on every developer
    machine.
    """

    def test_the_conftest_pins_what_rendering_depends_on(self):
        # Width and colour both change the bytes an assertion sees. Pinning one
        # and not the other leaves half the problem.
        from tests.conftest import REPO_ROOT

        conftest = (REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
        for pinned in ("COLUMNS", "NO_COLOR", "FORCE_COLOR"):
            assert pinned in conftest, f"conftest no longer pins {pinned}"

    def test_the_parity_script_exports_what_a_runner_sets(self):
        # The script called itself "CI parity" while omitting the variables that
        # change rendering, so it could not catch a rendering difference.
        from tests.conftest import REPO_ROOT

        script = (REPO_ROOT / "scripts" / "ci-local.sh").read_text(encoding="utf-8")
        assert "export GITHUB_ACTIONS=true" in script
        assert "export CI=true" in script

    def test_no_test_searches_rendered_output_for_an_option_name(self):
        # `rich` styles an option one hyphen-separated run at a time, so
        # `--changed-only` can arrive as three escape-wrapped fragments. Ask the
        # command's parameters instead.
        import re

        from tests.conftest import REPO_ROOT

        pattern = re.compile(r'assert\s+"(--[\w-]+)"\s+in\s+\w*(?:result\.)?output')
        offenders = []
        for path in (REPO_ROOT / "tests").rglob("test_*.py"):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    offenders.append(f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()}")
        assert not offenders, (
            "these search rendered output for an option name, which colour "
            "breaks:\n  " + "\n  ".join(offenders)
        )

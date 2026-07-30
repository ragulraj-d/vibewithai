"""Tests for the public package surface, lazy loading and import cost.

Import time is a product requirement, not a nice-to-have: the SDK is meant to sit
inside editor plugins and pre-commit hooks where a slow import is felt on every
invocation. These tests fail the build if that regresses.
"""

from __future__ import annotations

import subprocess
import sys
from types import ModuleType
from typing import Any

import pytest

import vibewithai
from tests.conftest import REPO_ROOT

#: Budget for `import vibewithai` in a cold subprocess.
IMPORT_BUDGET_MS = 100.0

#: Modules that must NOT be imported as a side effect of importing the package.
#: Each one represents real work (config parsing, HTTP setup, terminal probing)
#: that must be deferred until a caller actually needs it.
_FORBIDDEN_EAGER_IMPORTS = ("httpx", "typer", "rich", "vibewithai.config", "vibewithai.cli")


def _run(code: str) -> subprocess.CompletedProcess[str]:
    """Execute ``code`` in a clean interpreter with imports isolated."""
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


class TestPublicSurface:
    def test_exposes_a_version(self):
        assert isinstance(vibewithai.__version__, str)
        assert vibewithai.__version__.count(".") >= 2

    def test_every_exported_name_resolves(self):
        for name in vibewithai.__all__:
            assert getattr(vibewithai, name) is not None, name

    def test_all_matches_exports(self):
        # __all__ is written out literally for static analysers; this keeps it
        # from drifting away from the lazy loader's export table.
        assert set(vibewithai.__all__) == set(vibewithai._EXPORTS) | {"__version__"}

    def test_dir_matches_all(self):
        assert set(dir(vibewithai)) == set(vibewithai.__all__)

    def test_no_export_resolves_to_a_module(self):
        # A submodule named after a public function silently shadows it: a
        # `from .stream import ...` inside the package rebinds `stream` to the
        # module, and `vibewithai.stream(...)` then fails at the call site
        # rather than at import.
        modules = {
            name for name in vibewithai.__all__ if isinstance(getattr(vibewithai, name), ModuleType)
        }
        assert not modules, f"these exports are modules, not values: {sorted(modules)}"

    def test_unknown_attributes_raise_attribute_error(self):
        with pytest.raises(AttributeError, match="no attribute"):
            _ = vibewithai.definitely_not_a_real_symbol

    def test_repeated_access_returns_the_same_object(self):
        assert vibewithai.Severity is vibewithai.Severity

    def test_key_types_are_reachable_from_the_top_level(self):
        assert vibewithai.Severity.HIGH.value == "high"
        assert vibewithai.Status.SUCCESS.exit_code == 0
        assert vibewithai.CommandResult(command="check").ok is True


class TestImportCost:
    def test_import_stays_within_budget(self):
        # Measured in a cold subprocess: an in-process timing would be
        # meaningless once the module is already in sys.modules.
        code = (
            "import time, importlib\n"
            "start = time.perf_counter()\n"
            "importlib.import_module('vibewithai')\n"
            "print((time.perf_counter() - start) * 1000)\n"
        )
        # Best of several runs. A shared CI runner can stall an individual
        # process for tens of milliseconds through no fault of the code; the
        # fastest run measures what the import actually costs.
        timings = []
        for _ in range(5):
            result = _run(code)
            assert result.returncode == 0, result.stderr
            timings.append(float(result.stdout.strip()))
        elapsed_ms = min(timings)
        assert (
            elapsed_ms < IMPORT_BUDGET_MS
        ), f"import took {elapsed_ms:.1f}ms (budget {IMPORT_BUDGET_MS}ms), all runs: {timings}"

    @pytest.mark.parametrize("module", _FORBIDDEN_EAGER_IMPORTS)
    def test_heavy_modules_are_not_imported_eagerly(self, module):
        result = _run(f"import sys, vibewithai; print({module!r} in sys.modules)")
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "False", f"{module} was imported eagerly"

    def test_import_performs_no_filesystem_or_network_work(self):
        # Guards the "no side effects at import" promise: if the package read
        # config or probed a provider, these hooks would fire.
        code = """
import builtins, socket, sys
opened, connected = [], []
real_open = builtins.open
def tracking_open(file, *a, **k):
    opened.append(str(file))
    return real_open(file, *a, **k)
builtins.open = tracking_open
def blocked(*a, **k):
    connected.append(a)
    raise AssertionError("network access during import")
socket.socket.connect = blocked
import vibewithai
builtins.open = real_open
print(len([p for p in opened if not p.endswith(('.py', '.pyc'))]), len(connected))
"""
        result = _run(code)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "0 0"

    def test_touching_a_symbol_loads_only_its_module(self):
        result = _run(
            "import sys, vibewithai; vibewithai.Severity; "
            "print('vibewithai.models' in sys.modules, 'vibewithai.config' in sys.modules)"
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "True False"


class TestConsoleScript:
    def test_version_flag_reports_the_version(self):
        result = subprocess.run(
            [sys.executable, "-m", "vibewithai.cli", "--version"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert vibewithai.__version__ in result.stdout


class TestPackagingClaims:
    """A classifier nothing tests is a promise to users nobody checked."""

    def test_every_claimed_python_version_is_in_the_ci_matrix(self):
        import re
        import tomllib

        root = REPO_ROOT
        metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        claimed = {
            c.rsplit(" :: ", 1)[1]
            for c in metadata["project"]["classifiers"]
            if c.startswith("Programming Language :: Python :: 3.")
        }

        workflow = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        line = next(ln for ln in workflow.splitlines() if "python-version: [" in ln)
        tested = set(re.findall(r'"([\d.]+)"', line))

        assert claimed <= tested, f"claimed but never tested: {sorted(claimed - tested)}"

    def test_the_declared_minimum_matches_the_runtime_guard(self):
        import tomllib

        from vibewithai.core.runtime import MINIMUM_PYTHON

        root = REPO_ROOT
        metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        declared = metadata["project"]["requires-python"].lstrip(">=")
        assert declared == ".".join(map(str, MINIMUM_PYTHON))

    def test_the_version_is_a_release_version(self):
        import vibewithai

        # Guards against shipping a dev or local-version suffix to the index.
        assert "+" not in vibewithai.__version__
        assert "dev" not in vibewithai.__version__


class TestEveryModuleIsImportable:
    """A module that ships but cannot be imported fails only for the user.

    The restructure into packages made this worth checking: a package missing
    from the wheel, or a module with a broken deferred import, produces a clean
    build, a passing test run, and an ImportError on someone else's machine.
    """

    def _modules(self) -> list[str]:
        from tests.conftest import SRC_ROOT

        found = []
        for path in sorted(SRC_ROOT.rglob("*.py")):
            relative = path.relative_to(SRC_ROOT.parent)
            parts = list(relative.with_suffix("").parts)
            if parts[-1] == "__init__":
                parts.pop()
            if parts[-1:] == ["__main__"]:
                continue  # importing it would run the CLI
            found.append(".".join(parts))
        return found

    def test_the_scan_finds_the_modules(self):
        # Guards the test itself: an empty list would pass vacuously.
        assert len(self._modules()) > 50

    def test_every_module_imports_cleanly(self):
        import importlib

        failures = []
        for name in self._modules():
            try:
                importlib.import_module(name)
            except Exception as exc:
                failures.append(f"{name}: {type(exc).__name__}: {exc}")
        assert not failures, failures

    def test_importing_everything_does_not_change_the_public_surface(self):
        # Eagerly importing every submodule must not add or remove a name from
        # the lazy root, or `dir(vibewithai)` would depend on what else ran.
        import importlib

        before = set(dir(vibewithai))
        for name in self._modules():
            importlib.import_module(name)
        assert set(dir(vibewithai)) == before


class TestInstallShape:
    """What `pip install vibewithai` gets you, pinned.

    The analysis backends moved from an `[analysis]` extra into the base
    dependencies, because gating them meant the default install produced a tool
    that ran and found almost nothing. These keep that true, and keep the old
    extra resolvable for anyone whose CI file or lockfile still names it.
    """

    def _metadata(self) -> dict[str, Any]:
        import tomllib

        from tests.conftest import REPO_ROOT

        return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    def test_the_analysis_backends_are_ordinary_dependencies(self):
        declared = " ".join(self._metadata()["project"]["dependencies"])
        for backend in ("ruff", "bandit", "radon", "libcst"):
            assert backend in declared, f"{backend} is not in the base install"

    def test_the_analysis_extra_still_resolves(self):
        # Removing it outright would break `pip install vibewithai[analysis]`
        # wherever that string is already written down.
        extras = self._metadata()["project"]["optional-dependencies"]
        assert "analysis" in extras
        assert extras["analysis"] == [], "the extra should add nothing beyond the base install"

    def test_a_default_install_can_actually_analyse(self):
        # The point of the change: a fresh install finds real problems rather
        # than reporting that its analyzers are missing.
        from vibewithai.analysis import available_analyzers

        available = set(available_analyzers())
        assert {"ruff", "bandit", "radon"} <= available, f"only {sorted(available)} available"

    def test_no_message_sends_anyone_to_the_extra(self):
        # Advice to `pip install vibewithai[analysis]` now names a command that
        # changes nothing, which is worse than no advice.
        import re

        from tests.conftest import SRC_ROOT

        offenders = [
            f"{path.relative_to(SRC_ROOT)}:{n}"
            for path in SRC_ROOT.rglob("*.py")
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            if re.search(r"vibewithai\[analysis\]", line)
        ]
        assert not offenders, offenders


class TestReadmeIsTrue:
    """The README is the PyPI project page. A stale number there is public.

    It drifted three ways at once — a dependency list that contradicted the
    install instructions two paragraphs above it, a command count that missed
    `stream`, and a test badge from four commits earlier. Counts belong to code,
    so the code checks them.
    """

    def _readme(self) -> str:
        from tests.conftest import REPO_ROOT

        return (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    def test_the_command_count_is_right(self):
        from vibewithai.commands import api

        words = {
            19: "Nineteen",
            20: "Twenty",
            21: "Twenty-one",
            22: "Twenty-two",
        }
        actual = len(api.__all__)
        assert (
            f"{words[actual]} commands" in self._readme()
        ), f"the README does not say there are {actual} commands"

    def test_the_provider_count_is_right(self):
        from vibewithai.providers.specs import PROVIDER_SPECS

        assert f"All {len(PROVIDER_SPECS)} work with an API key alone" in self._readme()

    def test_the_dependency_count_is_right(self):
        import tomllib

        from tests.conftest import REPO_ROOT

        metadata = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        count = len(metadata["project"]["dependencies"])
        readme = self._readme()
        assert f"| Runtime dependencies | {count} |" in readme
        assert "Eight runtime dependencies" in readme if count == 8 else True

    def test_every_declared_dependency_is_named(self):
        # The list that contradicted itself: four packages named where eight
        # are installed.
        import re
        import tomllib

        from tests.conftest import REPO_ROOT

        metadata = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        readme = self._readme()
        names = [re.split(r"[><=~!\[]", dep)[0] for dep in metadata["project"]["dependencies"]]
        missing = [name for name in names if f"`{name}`" not in readme]
        assert not missing, f"installed but never mentioned in the README: {missing}"

    def test_the_stated_version_matches_the_package(self):
        import vibewithai

        assert (
            f"**{vibewithai.__version__}.**" in self._readme()
        ), f"the README's Status section does not say {vibewithai.__version__}"

    def test_the_python_versions_match_the_classifiers(self):
        import tomllib

        from tests.conftest import REPO_ROOT

        metadata = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        claimed = sorted(
            c.rsplit(" :: ", 1)[1]
            for c in metadata["project"]["classifiers"]
            if c.startswith("Programming Language :: Python :: 3.")
        )
        span = f"{claimed[0]}–{claimed[-1]}"
        assert span in self._readme(), f"the README does not say it supports {span}"


class TestReadmeLinksWorkOnPyPI:
    """The README is rendered on PyPI, where relative links do not resolve.

    A relative `docs/guide/installation.md` becomes
    `https://pypi.org/project/vibewithai/docs/guide/installation.md` and 404s.
    Twenty-two links shipped that way before anyone clicked one.
    """

    REPO = "https://github.com/ragulraj-d/vibewithai"

    def _links(self) -> list[tuple[str, str]]:
        import re

        from tests.conftest import REPO_ROOT

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        return [(m.group(1), m.group(2)) for m in re.finditer(r"\[([^\]]+)\]\(([^)]+)\)", readme)]

    def test_the_scan_finds_the_links(self):
        assert len(self._links()) > 20

    def test_no_link_is_relative(self):
        relative = [
            f"[{label}]({target})"
            for label, target in self._links()
            if not target.startswith(("http://", "https://", "mailto:", "#"))
        ]
        assert not relative, (
            "these 404 on the PyPI project page; use the full "
            f"{self.REPO}/blob/main/... URL:\n  " + "\n  ".join(relative)
        )

    def test_every_repository_link_points_at_something_real(self):
        # An absolute link to a moved file is worse than a relative one: it
        # looks right and fails silently for the reader instead of the author.
        import re

        from tests.conftest import REPO_ROOT

        pattern = re.compile(rf"{re.escape(self.REPO)}/(blob|tree)/main/([^)#]+)")
        broken = []
        for label, target in self._links():
            match = pattern.fullmatch(target.split("#")[0])
            if not match:
                continue
            kind, path = match.group(1), match.group(2).rstrip("/")
            resolved = REPO_ROOT / path
            if not resolved.exists():
                broken.append(f"[{label}] -> {path} does not exist")
            elif resolved.is_dir() and kind == "blob":
                broken.append(f"[{label}] -> {path} is a directory, needs /tree/")
            elif resolved.is_file() and kind == "tree":
                broken.append(f"[{label}] -> {path} is a file, needs /blob/")
        assert not broken, broken

"""Adapters for optional third-party analysis backends.

Ruff, Bandit and Radon are invoked as subprocesses rather than imported. That is
a deliberate trade-off:

* Their Python APIs are internal and change between minor releases; the JSON CLI
  output is the stable, documented contract.
* A crash or a pathological input in a third-party analyzer cannot take down the
  host process.
* The user's own pinned version is used, so results match what their CI reports.

The cost is process-spawn overhead, which the pipeline amortises by invoking each
tool once for a whole batch of files rather than once per file.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Final

from vibewithai.analysis.base import severity_from
from vibewithai.core.logging import get_logger
from vibewithai.models import Finding, Severity, SourceLocation

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from vibewithai.config import Config
    from vibewithai.scanner import ModuleInfo

__all__ = ["BanditAnalyzer", "RadonAnalyzer", "RuffAnalyzer"]

_log = get_logger(__name__)

#: Hard ceiling on any analyzer subprocess. A hung tool must never hang the SDK.
_SUBPROCESS_TIMEOUT: Final = 120.0

#: Radon maintainability-index grades that indicate real trouble.
_MI_POOR: Final = 20.0

#: Scores below this threshold are severe enough to deserve a high finding.
_MI_HIGH_SEVERITY: Final = 10.0


@lru_cache(maxsize=8)
def _resolve(tool: str) -> tuple[str, ...] | None:
    """Return the command prefix that invokes ``tool``, or ``None`` if absent.

    PATH alone is not enough. A user who runs ``python -m`` from outside an
    activated virtualenv has the tool installed in ``site-packages`` but not on
    PATH, so ``shutil.which`` misses it. Falling back to
    ``<interpreter> -m <tool>`` finds it in exactly that common case.

    Args:
        tool: Executable and module name, e.g. ``"ruff"``.

    Returns:
        Argv prefix, or ``None`` when the tool is not installed.
    """
    executable = shutil.which(tool)
    if executable:
        return (executable,)

    from vibewithai.core.runtime import is_installed

    if is_installed(tool):
        return (sys.executable, "-m", tool)
    return None


def _run_tool(argv: Sequence[str], cwd: Path, tool: str) -> str | None:
    """Run an analysis tool and return its stdout.

    Args:
        argv: Full command line. Never passed through a shell.
        cwd: Working directory, so the tool picks up the project's own config.
        tool: Tool name, for log messages.

    Returns:
        Captured stdout, or ``None`` when the tool could not be run. Analyzer
        failure is never fatal — the pipeline continues with the other backends.
    """
    prefix = _resolve(tool)
    if prefix is None:
        return None
    try:
        completed = subprocess.run(  # noqa: S603 - argv is a fixed list, shell=False
            [*prefix, *argv[1:]],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT,
            check=False,
        )
    except FileNotFoundError:
        _log.debug("analyzer not on PATH", extra={"tool": tool})
        return None
    except subprocess.TimeoutExpired:
        _log.warning("analyzer timed out", extra={"tool": tool, "timeout": _SUBPROCESS_TIMEOUT})
        return None
    except OSError as exc:  # pragma: no cover - platform-specific
        _log.warning("analyzer could not start", extra={"tool": tool, "error": str(exc)})
        return None

    # These tools exit non-zero when they find issues, which is success for us.
    if completed.returncode not in (0, 1) and not completed.stdout.strip():
        _log.warning(
            "analyzer failed",
            extra={"tool": tool, "code": completed.returncode, "stderr": completed.stderr[:200]},
        )
        return None
    return completed.stdout


def _load_json(raw: str | None, tool: str) -> Any:
    """Parse JSON output, returning ``None`` on malformed input."""
    if not raw or not raw.strip():
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        _log.warning("analyzer produced invalid JSON", extra={"tool": tool, "error": str(exc)})
        return None


class RuffAnalyzer:
    """Lint findings from Ruff.

    Runs against the project's own Ruff configuration, so results agree with
    what the user sees in their editor and CI rather than a second opinion.
    """

    name = "ruff"

    def available(self) -> bool:
        """Return whether ruff is installed, on PATH or as a module."""
        return _resolve("ruff") is not None

    def analyze(self, module: ModuleInfo, config: Config) -> list[Finding]:
        """Lint a single module.

        Args:
            module: Module to lint.
            config: Active configuration.

        Returns:
            One finding per diagnostic.
        """
        return self.analyze_many([module], config)

    def analyze_many(self, modules: Sequence[ModuleInfo], config: Config) -> list[Finding]:
        """Lint several modules in one invocation.

        Batching matters: spawning Ruff once for 500 files is roughly 500 times
        cheaper than spawning it per file.

        Args:
            modules: Modules to lint.
            config: Active configuration.

        Returns:
            Findings across all modules.
        """
        targets = [str(m.absolute) for m in modules if m.ok]
        if not targets:
            return []

        raw = _run_tool(
            ["ruff", "check", "--output-format=json", "--exit-zero", "--no-cache", *targets],
            config.project_root,
            self.name,
        )
        payload = _load_json(raw, self.name)
        if not isinstance(payload, list):
            return []

        findings: list[Finding] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "")
            location = item.get("location") or {}
            fix = item.get("fix") or {}
            findings.append(
                Finding(
                    title=(
                        f"{code}: {item.get('message', 'lint issue')}"
                        if code
                        else str(item.get("message", "lint issue"))
                    ),
                    detail=str(fix.get("message") or item.get("message") or ""),
                    severity=_ruff_severity(code),
                    location=SourceLocation(
                        path=_relative(str(item.get("filename", "")), config.project_root),
                        line=location.get("row"),
                        column=max(0, int(location.get("column", 1)) - 1),
                    ),
                    rule_id=code or None,
                    source=self.name,
                    tags=("lint",),
                )
            )
        return findings


def _ruff_severity(code: str) -> Severity:
    """Map a Ruff rule code onto a severity.

    The prefix encodes the rule family, which is a far better severity signal
    than the message text: ``S`` is Bandit-derived security, ``E9``/``F8`` are
    genuine errors, ``D`` is documentation style.

    Args:
        code: Ruff rule code, e.g. ``"F401"``.

    Returns:
        The mapped severity.
    """
    if not code:
        return Severity.LOW
    if code.startswith("S"):
        return Severity.HIGH
    if code.startswith(("E9", "F8", "B0", "PLE")):
        return Severity.HIGH
    if code.startswith(("F", "B", "ASYNC", "PLW", "RUF")):
        return Severity.MEDIUM
    if code.startswith(("D", "ANN", "COM", "Q", "T20")):
        return Severity.INFO
    return Severity.LOW


class BanditAnalyzer:
    """Security findings from Bandit."""

    name = "bandit"

    def available(self) -> bool:
        """Return whether bandit is installed, on PATH or as a module."""
        return _resolve("bandit") is not None

    def analyze(self, module: ModuleInfo, config: Config) -> list[Finding]:
        """Scan a single module for security issues."""
        return self.analyze_many([module], config)

    def analyze_many(self, modules: Sequence[ModuleInfo], config: Config) -> list[Finding]:
        """Scan several modules in one invocation.

        Args:
            modules: Modules to scan.
            config: Active configuration.

        Returns:
            One finding per security issue, with severity combining Bandit's own
            severity and its confidence — a high-severity, low-confidence result
            is downgraded, because false positives that block a build get the
            whole tool switched off.
        """
        targets = [str(m.absolute) for m in modules if m.ok]
        if not targets:
            return []

        raw = _run_tool(
            ["bandit", "--format", "json", "--quiet", *targets],
            config.project_root,
            self.name,
        )
        payload = _load_json(raw, self.name)
        if not isinstance(payload, dict):
            return []

        findings: list[Finding] = []
        for item in payload.get("results", []):
            if not isinstance(item, dict):
                continue
            severity = severity_from(str(item.get("issue_severity", "medium")), Severity.MEDIUM)
            confidence = str(item.get("issue_confidence", "MEDIUM")).upper()
            if confidence == "LOW" and severity > Severity.MEDIUM:
                severity = Severity.MEDIUM
            findings.append(
                Finding(
                    title=str(item.get("issue_text", "security issue")),
                    detail=(
                        f"{item.get('issue_cwe', {}).get('link', '')}\n" f"{item.get('code', '')}"
                    ).strip(),
                    severity=severity,
                    location=SourceLocation(
                        path=_relative(str(item.get("filename", "")), config.project_root),
                        line=item.get("line_number"),
                    ),
                    rule_id=str(item.get("test_id") or "") or None,
                    source=self.name,
                    confidence={"HIGH": 1.0, "MEDIUM": 0.7, "LOW": 0.4}.get(confidence, 0.7),
                    tags=("security",),
                )
            )
        return findings


class RadonAnalyzer:
    """Maintainability-index findings from Radon.

    Complements the built-in cyclomatic complexity check: the maintainability
    index also accounts for volume and comment density, so it catches long,
    undocumented modules that are individually simple but collectively opaque.
    """

    name = "radon"

    def available(self) -> bool:
        """Return whether radon is installed, on PATH or as a module."""
        return _resolve("radon") is not None

    def analyze(self, module: ModuleInfo, config: Config) -> list[Finding]:
        """Measure a single module's maintainability."""
        return self.analyze_many([module], config)

    def analyze_many(self, modules: Sequence[ModuleInfo], config: Config) -> list[Finding]:
        """Measure maintainability across several modules.

        Args:
            modules: Modules to measure.
            config: Active configuration.

        Returns:
            One finding per module scoring below the maintainability threshold.
        """
        targets = [str(m.absolute) for m in modules if m.ok]
        if not targets:
            return []

        raw = _run_tool(["radon", "mi", "--json", *targets], config.project_root, self.name)
        payload = _load_json(raw, self.name)
        if not isinstance(payload, dict):
            return []

        findings: list[Finding] = []
        for filename, result in payload.items():
            if not isinstance(result, dict) or "mi" not in result:
                continue
            index = float(result["mi"])
            if index >= _MI_POOR:
                continue
            findings.append(
                Finding(
                    title=f"Low maintainability index ({index:.1f}/100)",
                    detail=(
                        f"Radon grades this module {result.get('rank', '?')}. A score below "
                        f"{_MI_POOR:.0f} usually means the file is long, densely branched and "
                        f"under-commented — the combination that makes changes risky."
                    ),
                    severity=Severity.MEDIUM if index >= _MI_HIGH_SEVERITY else Severity.HIGH,
                    location=SourceLocation(path=_relative(filename, config.project_root)),
                    rule_id="MI",
                    source=self.name,
                    tags=("maintainability",),
                )
            )
        return findings


def _relative(filename: str, root: Path) -> str:
    """Return ``filename`` relative to ``root`` when possible."""
    from pathlib import Path as _Path

    if not filename:
        return ""
    try:
        return _Path(filename).resolve().relative_to(root).as_posix()
    except ValueError:
        return filename

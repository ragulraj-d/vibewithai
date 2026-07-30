"""Analyzer interface and registry.

An analyzer turns source code into :class:`~vibewithai.models.Finding` objects.
Local analyzers run *before* any model is consulted — they are deterministic,
free, and answer most questions on their own. The AI is reserved for the
reasoning that static tools genuinely cannot do.

Two rules every analyzer obeys:

* **Unavailability is not failure.** A missing optional backend reports
  ``available() is False`` and is skipped. Partial analysis is useful; an aborted
  run is not.
* **Severity is honest.** Inflating severity to get attention makes quality gates
  meaningless, so tool severities are mapped conservatively.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from vibewithai.core.logging import get_logger
from vibewithai.models import Severity

if TYPE_CHECKING:
    from pathlib import Path

    from vibewithai.config import Config
    from vibewithai.models import Finding
    from vibewithai.scanner import ModuleInfo

__all__ = [
    "Analyzer",
    "available_analyzers",
    "get_analyzer",
    "register_analyzer",
]

_log = get_logger(__name__)

_lock = threading.RLock()
_registry: dict[str, Analyzer] = {}


@runtime_checkable
class Analyzer(Protocol):
    """Structural interface every static-analysis backend implements."""

    name: str

    def available(self) -> bool:
        """Return whether this analyzer can run in the current environment.

        Must not raise. A missing optional dependency returns ``False``.
        """
        ...

    def analyze(self, module: ModuleInfo, config: Config) -> list[Finding]:
        """Analyse one module and return findings.

        Args:
            module: The parsed module to inspect.
            config: Active configuration.

        Returns:
            Findings, possibly empty. Must not raise for ordinary bad input;
            record the problem as a finding instead.
        """
        ...


def register_analyzer(analyzer: Analyzer) -> None:
    """Register an analyzer, replacing any existing one with the same name.

    This is the extension point plugins use to add checks.

    Args:
        analyzer: The analyzer to register.
    """
    with _lock:
        _registry[analyzer.name] = analyzer
    _log.debug("analyzer registered", extra={"analyzer": analyzer.name})


def get_analyzer(name: str) -> Analyzer | None:
    """Return the analyzer registered under ``name``, or ``None``."""
    with _lock:
        return _registry.get(name.strip().lower())


def available_analyzers() -> list[str]:
    """Return the names of every registered analyzer that can currently run."""
    with _lock:
        candidates = list(_registry.values())
    return sorted(a.name for a in candidates if _safe_available(a))


def all_analyzers() -> list[Analyzer]:
    """Return every registered analyzer, whether or not it can run."""
    with _lock:
        return sorted(_registry.values(), key=lambda a: a.name)


def _safe_available(analyzer: Analyzer) -> bool:
    """Call ``available()`` defensively; a broken analyzer must not break discovery."""
    try:
        return analyzer.available()
    except Exception as exc:
        _log.debug(
            "analyzer availability check failed",
            extra={"analyzer": analyzer.name, "error": str(exc)},
        )
        return False


def severity_from(value: str, default: Severity = Severity.LOW) -> Severity:
    """Map an external tool's severity string onto ours.

    Args:
        value: The tool's severity label, in any casing.
        default: Returned when the label is unrecognised.

    Returns:
        The corresponding :class:`~vibewithai.models.Severity`.
    """
    normalised = value.strip().lower()
    mapping = {
        "critical": Severity.CRITICAL,
        "blocker": Severity.CRITICAL,
        "high": Severity.HIGH,
        "error": Severity.HIGH,
        "major": Severity.HIGH,
        "medium": Severity.MEDIUM,
        "moderate": Severity.MEDIUM,
        "warning": Severity.MEDIUM,
        "low": Severity.LOW,
        "minor": Severity.LOW,
        "convention": Severity.LOW,
        "info": Severity.INFO,
        "note": Severity.INFO,
        "refactor": Severity.INFO,
    }
    return mapping.get(normalised, default)


def resolve_path(module: ModuleInfo, root: Path) -> str:
    """Return a display path for ``module``, relative to ``root`` when possible."""
    try:
        return module.absolute.relative_to(root).as_posix()
    except ValueError:
        return module.path

"""Self-diagnosis: what is installed, what is configured, what is broken.

Every check here answers a question someone is about to ask support. They exist
as data rather than as printed lines because the same answers are needed in
three places — a terminal, a CI log that has to be greppable, and a bug report
someone pastes into an issue — and re-deriving them per surface is how those
three drift apart.

Nothing here raises. A diagnostic that fails to run is itself a finding, and a
tool that crashes while explaining why something crashed is worse than useless.

Example:
    >>> import vibewithai
    >>> report = vibewithai.doctor()          # doctest: +SKIP
    >>> report.ok                             # doctest: +SKIP
    True
    >>> [c.name for c in report.failures]     # doctest: +SKIP
    ['credentials']
"""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from vibewithai.core.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

__all__ = ["Check", "Diagnosis", "doctor"]

_log = get_logger(__name__)

#: Permission bits a credentials file must have: readable by its owner only.
OWNER_ONLY: Final = 0o600


@dataclass(frozen=True, slots=True)
class Check:
    """The outcome of one diagnostic.

    Args:
        name: Short identifier, stable across releases so scripts can key on it.
        ok: Whether this aspect of the installation is healthy.
        detail: What was actually found, for a human to read.
        remediation: How to fix it. Empty when there is nothing to fix.
        severity: ``error`` if the SDK cannot work without this, ``warning`` if
            it works with reduced capability, ``info`` for pure observation.
    """

    name: str
    ok: bool
    detail: str
    remediation: str = ""
    severity: str = "warning"

    def __post_init__(self) -> None:
        """Clear the remediation on a passing check.

        Each probe supplies its fix unconditionally, because the fix belongs
        beside the condition that needs it. Clearing it here keeps the promise
        the field makes: if it is non-empty, there is something to do.
        """
        if self.ok and self.remediation:
            object.__setattr__(self, "remediation", "")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable mapping."""
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "remediation": self.remediation,
            "severity": self.severity,
        }


@dataclass(slots=True)
class Diagnosis:
    """Every diagnostic from one run.

    Args:
        checks: Results, in the order they were run.
    """

    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Whether nothing needs attention."""
        return all(check.ok for check in self.checks)

    @property
    def usable(self) -> bool:
        """Whether the SDK can run at all.

        Distinct from :attr:`ok`: a missing optional analyzer is worth
        reporting, but it does not stop anything from working. Conflating the
        two would make a healthy install look broken.
        """
        return not any(c.severity == "error" and not c.ok for c in self.checks)

    @property
    def failures(self) -> list[Check]:
        """Checks that need attention, most serious first."""
        order = {"error": 0, "warning": 1, "info": 2}
        return sorted((c for c in self.checks if not c.ok), key=lambda c: order.get(c.severity, 3))

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable summary."""
        return {
            "ok": self.ok,
            "usable": self.usable,
            "checks": [check.to_dict() for check in self.checks],
            "remediation": [c.remediation for c in self.failures if c.remediation],
        }

    def __bool__(self) -> bool:
        """Whether nothing needs attention."""
        return self.ok

    def __iter__(self) -> Iterator[Check]:
        """Iterate over the checks."""
        return iter(self.checks)

    def __repr__(self) -> str:
        """Return a debug representation."""
        failed = len(self.failures)
        return f"Diagnosis(checks={len(self.checks)}, failures={failed}, usable={self.usable})"


def doctor() -> Diagnosis:
    """Run every diagnostic and return the results.

    Never raises: a check that cannot complete is reported as a failed check
    with the reason, because a diagnosis that aborts halfway tells you less than
    one that admits which part it could not determine.

    Returns:
        The :class:`Diagnosis`.

    Example:
        >>> report = doctor()                              # doctest: +SKIP
        >>> if not report.usable:                          # doctest: +SKIP
        ...     for check in report.failures:              # doctest: +SKIP
        ...         print(check.name, check.remediation)   # doctest: +SKIP
    """
    diagnosis = Diagnosis()
    for probe in (
        _check_python,
        _check_analyzers,
        _check_credentials,
        _check_project_config,
        _check_cache,
        _check_credential_permissions,
        _check_provider_health,
    ):
        diagnosis.checks.append(_safely(probe))
    return diagnosis


def _safely(probe: Callable[[], Check]) -> Check:
    """Run one probe, turning an unexpected failure into a reported check."""
    try:
        return probe()
    except Exception as exc:  # pragma: no cover - defensive
        name = probe.__name__.removeprefix("_check_")
        _log.debug("diagnostic failed", extra={"check": name, "error": str(exc)})
        return Check(
            name=name,
            ok=False,
            detail=f"could not be determined: {exc}",
            remediation=f"Report this at https://github.com/ragulraj-d/vibewithai/issues ({name}).",
        )


def _check_python() -> Check:
    """Whether the interpreter is new enough."""
    from vibewithai.core.runtime import MINIMUM_PYTHON

    current = sys.version_info[:2]
    required = ".".join(map(str, MINIMUM_PYTHON))
    return Check(
        name="python",
        ok=current >= MINIMUM_PYTHON,
        detail=f"{current[0]}.{current[1]}",
        remediation=f"Upgrade to Python {required} or newer.",
        severity="error",
    )


def _check_analyzers() -> Check:
    """Which optional static-analysis backends are installed."""
    from vibewithai.core import runtime_info

    backends = runtime_info()["optional_backends"]
    present = [name for name, ok in backends.items() if ok]
    missing = [name for name, ok in backends.items() if not ok]
    return Check(
        name="analyzers",
        ok=not missing,
        detail=", ".join(present) or "none",
        remediation=(
            # They are ordinary dependencies now, so absence means a damaged or
            # partial environment rather than a missing opt-in.
            f"pip install --force-reinstall vibewithai  (missing: {', '.join(missing)})"
            if missing
            else ""
        ),
    )


def _check_credentials() -> Check:
    """Whether any provider credential is available."""
    from vibewithai.config import CredentialStore

    configured = CredentialStore().providers()
    return Check(
        name="credentials",
        ok=bool(configured),
        detail=", ".join(configured) if configured else "none configured",
        remediation="Run `vibewithai init`, or set VIBEWITHAI_<PROVIDER>_API_KEY.",
        # A warning, not an error: static analysis is the foundation and works
        # without any provider at all.
        severity="warning",
    )


def _check_project_config() -> Check:
    """Which configuration file is in effect, if any."""
    from vibewithai.config import find_project_config

    found = find_project_config()
    return Check(
        name="project config",
        ok=True,
        detail=str(found) if found else "using defaults",
        severity="info",
    )


def _check_cache() -> Check:
    """Whether the cache directory exists and can be written to."""
    from vibewithai.config import cache_dir

    path: Path = cache_dir()
    try:
        path.mkdir(parents=True, exist_ok=True)
        writable = os.access(path, os.W_OK)
    except OSError as exc:
        return Check(
            name="cache",
            ok=False,
            detail=f"{path} ({exc.strerror or exc})",
            remediation=f"Make {path} writable, or set VIBEWITHAI_CACHE_DIR.",
        )
    return Check(
        name="cache",
        ok=writable,
        detail=str(path),
        remediation=f"Make {path} writable, or set VIBEWITHAI_CACHE_DIR.",
    )


def _check_credential_permissions() -> Check:
    """Whether the credentials file is readable only by its owner."""
    from vibewithai.config import credentials_file

    path = credentials_file()
    if not path.exists():
        return Check(
            name="credential perms",
            ok=True,
            detail="no stored credentials",
            severity="info",
        )
    if os.name == "nt":
        # POSIX mode bits do not describe Windows ACLs, and reporting 0o666 on a
        # correctly protected file would be a false alarm.
        return Check(
            name="credential perms",
            ok=True,
            detail="not checked on Windows",
            severity="info",
        )
    mode = stat.S_IMODE(path.stat().st_mode)
    return Check(
        name="credential perms",
        ok=mode == OWNER_ONLY,
        detail=oct(mode),
        remediation=f"chmod 600 {path}",
        severity="error" if mode != OWNER_ONLY else "info",
    )


def _check_provider_health() -> Check:
    """Whether any provider has been taken out of rotation this process.

    Only meaningful in a long-lived process that has already made calls. In a
    fresh one there is nothing to report, which is itself the answer.
    """
    from vibewithai.auth import get_auth_manager

    manager = get_auth_manager()
    if not manager.is_authenticated:
        return Check(
            name="provider health",
            ok=True,
            detail="no provider active",
            severity="info",
        )

    health = manager.router.status()
    unhealthy = [entry for entry in health if entry["state"] != "closed"]
    if not unhealthy:
        return Check(
            name="provider health",
            ok=True,
            detail=f"{len(health) or 1} provider(s), all healthy",
            severity="info",
        )
    described = ", ".join(
        f"{e['provider']} {e['state']} (retry in {e['retry_in']}s)" for e in unhealthy
    )
    return Check(
        name="provider health",
        ok=False,
        detail=described,
        remediation="Wait for the cooldown, or switch provider with --provider.",
    )

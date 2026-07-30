"""Runtime environment inspection and guard rails.

Used by the CLI and by :func:`vibewithai.login` to fail fast with an actionable
message on unsupported interpreters, and to attach environment detail to bug
reports and debug logs.
"""

from __future__ import annotations

import importlib.util
import platform
import sys
from typing import Any, Final

from vibewithai.__about__ import __version__
from vibewithai.exceptions import UnsupportedPythonVersionError

__all__ = ["MINIMUM_PYTHON", "ensure_supported_python", "is_installed", "runtime_info"]

#: Lowest interpreter version this library supports, as ``(major, minor)``.
MINIMUM_PYTHON: Final[tuple[int, int]] = (3, 11)


def ensure_supported_python(minimum: tuple[int, int] = MINIMUM_PYTHON) -> None:
    """Verify the running interpreter meets the minimum supported version.

    Args:
        minimum: Required ``(major, minor)`` version.

    Raises:
        UnsupportedPythonVersionError: If the interpreter is too old.

    Example:
        >>> ensure_supported_python((3, 11))
    """
    if sys.version_info[:2] < minimum:
        running = ".".join(str(part) for part in sys.version_info[:3])
        raise UnsupportedPythonVersionError(
            running=running,
            required=".".join(str(part) for part in minimum),
        )


def is_installed(module: str) -> bool:
    """Return whether an optional dependency can be imported.

    Uses :func:`importlib.util.find_spec`, so the module is located without being
    executed — no import side effects and no measurable cost.

    Args:
        module: Top-level module name, e.g. ``"ruff"``.

    Returns:
        ``True`` if the module is importable.
    """
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def runtime_info() -> dict[str, Any]:
    """Collect non-sensitive environment detail for diagnostics.

    Deliberately excludes environment variables, paths inside the user's home
    directory and anything else that could carry secrets or identity, so the
    output is safe to paste into a public issue.

    Returns:
        Mapping describing the library version, interpreter and platform, plus
        which optional analysis backends are available.
    """
    return {
        "vibewithai": __version__,
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "platform": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "optional_backends": {
            name: is_installed(name) for name in ("bandit", "libcst", "radon", "ruff")
        },
    }

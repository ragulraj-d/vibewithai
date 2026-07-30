"""Filesystem locations for configuration, cache and credentials.

Platform-appropriate directories come from :mod:`platformdirs`, so the library
respects ``XDG_CONFIG_HOME`` on Linux, ``~/Library/Application Support`` on
macOS and ``%LOCALAPPDATA%`` on Windows without any per-platform branching here.

Every location can be overridden with an environment variable, which is what
makes the whole library testable and CI-friendly:

===============================  ==========================================
``VIBEWITHAI_CONFIG_DIR``        user configuration directory
``VIBEWITHAI_CACHE_DIR``         cache directory
``VIBEWITHAI_CREDENTIALS_FILE``  exact path to the credentials file
===============================  ==========================================
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

from platformdirs import user_cache_dir, user_config_dir

__all__ = [
    "APP_NAME",
    "CONFIG_FILE_NAMES",
    "cache_dir",
    "credentials_file",
    "find_project_config",
    "find_project_root",
    "user_config_file",
    "user_dir",
]

#: Application name used for platform directory resolution.
APP_NAME: Final = "vibewithai"

#: Project-level configuration filenames, searched in order of preference.
CONFIG_FILE_NAMES: Final[tuple[str, ...]] = (
    "vibewithai.toml",
    ".vibewithai.toml",
    "pyproject.toml",
)

#: Markers that identify a project root during upward directory traversal,
#: ordered from most to least authoritative.
PROJECT_ROOT_MARKERS: Final[tuple[str, ...]] = (
    "pyproject.toml",
    "vibewithai.toml",
    ".vibewithai.toml",
    "setup.cfg",
    "setup.py",
    ".git",
)

#: Guard against pathological traversal on deeply nested or malformed paths.
_MAX_TRAVERSAL_DEPTH: Final = 64


def user_dir() -> Path:
    """Return the user configuration directory for ``vibewithai``.

    Returns:
        ``$VIBEWITHAI_CONFIG_DIR`` when set, otherwise the platform default.
    """
    override = os.environ.get("VIBEWITHAI_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    return Path(user_config_dir(APP_NAME, appauthor=False, roaming=False))


def user_config_file() -> Path:
    """Return the path to the user-level ``config.toml``."""
    return user_dir() / "config.toml"


def credentials_file() -> Path:
    """Return the path to the credentials file.

    Returns:
        ``$VIBEWITHAI_CREDENTIALS_FILE`` when set, otherwise
        ``<user config dir>/credentials.toml``.
    """
    override = os.environ.get("VIBEWITHAI_CREDENTIALS_FILE")
    if override:
        return Path(override).expanduser()
    return user_dir() / "credentials.toml"


def cache_dir() -> Path:
    """Return the cache directory.

    Returns:
        ``$VIBEWITHAI_CACHE_DIR`` when set, otherwise the platform cache
        location.
    """
    override = os.environ.get("VIBEWITHAI_CACHE_DIR")
    if override:
        return Path(override).expanduser()
    return Path(user_cache_dir(APP_NAME, appauthor=False))


def find_project_root(start: Path | str | None = None) -> Path:
    """Locate the project root by walking upwards from ``start``.

    Stops at the first directory containing any :data:`PROJECT_ROOT_MARKERS`
    entry. Traversal also stops at a filesystem boundary or at the user's home
    directory, so a stray marker far up the tree cannot capture an unrelated
    project.

    Args:
        start: Directory (or file, whose parent is used) to search from.
            Defaults to the current working directory.

    Returns:
        The detected project root, or the resolved ``start`` directory when no
        marker is found — callers always get a usable directory.

    Example:
        >>> root = find_project_root()
        >>> root.is_dir()
        True
    """
    origin = Path(start).expanduser() if start is not None else Path.cwd()
    origin = origin.resolve()
    if origin.is_file():
        origin = origin.parent

    home = Path.home().resolve()
    current = origin
    for _ in range(_MAX_TRAVERSAL_DEPTH):
        if any((current / marker).exists() for marker in PROJECT_ROOT_MARKERS):
            return current
        if current in (home, current.parent):
            break
        current = current.parent
    return origin


def find_project_config(root: Path | str | None = None) -> Path | None:
    """Return the project configuration file for ``root``, if one exists.

    ``pyproject.toml`` is only accepted when it actually declares a
    ``[tool.vibewithai]`` table, so its mere presence in a repository does not
    shadow a dedicated ``vibewithai.toml``.

    Args:
        root: Project root to inspect. Defaults to :func:`find_project_root`.

    Returns:
        Path to the configuration file, or ``None`` when the project has none.
    """
    base = Path(root).expanduser() if root is not None else find_project_root()
    for name in CONFIG_FILE_NAMES:
        candidate = base / name
        if not candidate.is_file():
            continue
        if name == "pyproject.toml" and not _declares_tool_table(candidate):
            continue
        return candidate
    return None


def _declares_tool_table(pyproject: Path) -> bool:
    """Return whether ``pyproject.toml`` contains a ``[tool.vibewithai]`` table."""
    import tomllib

    try:
        with pyproject.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return False
    return isinstance(data.get("tool", {}).get(APP_NAME), dict)

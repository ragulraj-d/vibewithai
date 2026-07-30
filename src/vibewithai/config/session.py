"""Process-wide active configuration.

The module-level public API (``vibewithai.check()``, ``vibewithai.review()``, ...)
needs an ambient configuration so callers are not forced to thread a ``Config``
through every call. That ambient state lives here, in exactly one place, behind a
lock — rather than being scattered as module globals across the package.

Advanced callers who want no ambient state at all can ignore this module and pass
an explicit ``config=`` to any command; nothing here is on that path.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from vibewithai.config.models import Config
from vibewithai.core.logging import get_logger

__all__ = [
    "get_active_config",
    "reset_active_config",
    "set_active_config",
    "using_config",
]

_log = get_logger(__name__)

_lock = threading.RLock()
_active: Config | None = None


def get_active_config(*, project_root: Path | str | None = None) -> Config:
    """Return the active configuration, loading it on first access.

    Args:
        project_root: Root to use if configuration has not been loaded yet.
            Ignored when a configuration is already active.

    Returns:
        The active :class:`~vibewithai.config.models.Config`.
    """
    global _active
    with _lock:
        if _active is None:
            from vibewithai.config.loader import load_config

            _active = load_config(project_root=project_root)
            _log.debug("active configuration initialised")
        return _active


def set_active_config(config: Config) -> Config:
    """Install ``config`` as the active configuration.

    Args:
        config: The configuration to activate.

    Returns:
        The installed configuration, for convenient chaining.

    Raises:
        TypeError: If ``config`` is not a :class:`~vibewithai.config.models.Config`.
    """
    # Guards untyped callers (plugins, JSON-derived config). The alias keeps the
    # check reachable for mypy, which would otherwise trust the annotation.
    candidate: object = config
    if not isinstance(candidate, Config):
        msg = f"Expected a Config instance, got {type(candidate).__name__}."
        raise TypeError(msg)
    global _active
    with _lock:
        _active = config
    return config


def reset_active_config() -> None:
    """Discard the active configuration so the next access reloads from disk."""
    global _active
    with _lock:
        _active = None


def update_active_config(**changes: Any) -> Config:
    """Apply ``changes`` to the active configuration in place.

    Args:
        **changes: Field names and values, as accepted by
            :meth:`~vibewithai.config.models.Config.with_overrides`.

    Returns:
        The newly active configuration.
    """
    with _lock:
        return set_active_config(get_active_config().with_overrides(**changes))


@contextmanager
def using_config(config: Config) -> Iterator[Config]:
    """Temporarily activate ``config`` for the duration of the block.

    Restores the previous configuration on exit, including when the block raises.
    Primarily used by tests and by hosts that serve multiple projects.

    Args:
        config: Configuration to activate.

    Yields:
        The activated configuration.

    Example:
        >>> from vibewithai.config import Config
        >>> with using_config(Config.default()) as cfg:
        ...     cfg.offline
        False
    """
    global _active
    with _lock:
        previous = _active
        _active = config
    try:
        yield config
    finally:
        with _lock:
            _active = previous

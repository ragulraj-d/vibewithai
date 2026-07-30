"""Core infrastructure: logging, caching and runtime environment checks.

This subpackage holds cross-cutting concerns that every other layer depends on.
It deliberately imports nothing from :mod:`vibewithai.config`, providers or
commands, keeping the dependency graph acyclic and bottom-up.
"""

from __future__ import annotations

from vibewithai.core.cache import Cache, CacheEntry, DiskCache, NullCache, cache_key
from vibewithai.core.logging import (
    LogFormat,
    LogLevel,
    configure_logging,
    get_logger,
    log_context,
)
from vibewithai.core.runtime import MINIMUM_PYTHON, ensure_supported_python, runtime_info

__all__ = [
    "MINIMUM_PYTHON",
    "Cache",
    "CacheEntry",
    "DiskCache",
    "LogFormat",
    "LogLevel",
    "NullCache",
    "cache_key",
    "configure_logging",
    "ensure_supported_python",
    "get_logger",
    "log_context",
    "runtime_info",
]

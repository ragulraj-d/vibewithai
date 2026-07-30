"""Reusable, dependency-light helpers shared across the library.

Nothing in this package imports from providers, commands or the CLI, keeping it
safely usable from any layer without risking an import cycle.
"""

from __future__ import annotations

from vibewithai.utils.fs import (
    atomic_write,
    backup_file,
    is_binary,
    is_within,
    iter_files,
    read_text,
    safe_write,
)
from vibewithai.utils.retry import RetryPolicy, is_retryable, retry_call
from vibewithai.utils.text import (
    estimate_tokens,
    fit_to_tokens,
    mask_middle,
    normalise_newlines,
    truncate,
    truncate_lines,
)

__all__ = [
    "RetryPolicy",
    "atomic_write",
    "backup_file",
    "estimate_tokens",
    "fit_to_tokens",
    "is_binary",
    "is_retryable",
    "is_within",
    "iter_files",
    "mask_middle",
    "normalise_newlines",
    "read_text",
    "retry_call",
    "safe_write",
    "truncate",
    "truncate_lines",
]

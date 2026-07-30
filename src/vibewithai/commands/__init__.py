"""The command layer: one function per engineering task.

Import these from the package root rather than here::

    import vibewithai
    vibewithai.check()
"""

from __future__ import annotations

from vibewithai.commands.api import (
    ask,
    changelog,
    chat,
    check,
    comment,
    commit,
    coverage,
    debug,
    deploy,
    document,
    explain,
    fix,
    generate,
    optimize,
    readme,
    refactor,
    review,
    security,
    stream,
    test,
)
from vibewithai.commands.engine import execute_task
from vibewithai.commands.streaming import ResultStream, stream_task

__all__ = [
    "ResultStream",
    "ask",
    "changelog",
    "chat",
    "check",
    "comment",
    "commit",
    "coverage",
    "debug",
    "deploy",
    "document",
    "execute_task",
    "explain",
    "fix",
    "generate",
    "optimize",
    "readme",
    "refactor",
    "review",
    "security",
    "stream",
    "stream_task",
    "test",
]

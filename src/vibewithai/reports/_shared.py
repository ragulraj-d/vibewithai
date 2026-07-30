"""Presentation constants and helpers shared by more than one renderer.

Separate from any single renderer so that a colour or a display limit is
defined once — a report that reads differently in the terminal and in HTML for
no reason is a report people stop trusting.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from vibewithai.models import Severity, Status

if TYPE_CHECKING:
    from vibewithai.models import CommandResult, Finding

__all__ = ["COLOURS", "DISPLAY_LIMIT", "STATUS_COLOURS", "ordered", "plain"]

#: Colour per severity, shared by the terminal and HTML renderers so a report
#: reads the same in both.
COLOURS: Final[dict[Severity, str]] = {
    Severity.CRITICAL: "bright_red",
    Severity.HIGH: "red",
    Severity.MEDIUM: "yellow",
    Severity.LOW: "cyan",
    Severity.INFO: "dim",
}

STATUS_COLOURS: Final[dict[Status, str]] = {
    Status.SUCCESS: "green",
    Status.WARNING: "yellow",
    Status.FAILED: "red",
    Status.ERROR: "bright_red",
    Status.SKIPPED: "dim",
}

#: Findings shown before the list is summarised. Beyond this a wall of output
#: stops being read at all.
DISPLAY_LIMIT: Final = 40


def plain(text: str) -> str:
    """Escape text so rich renders it literally.

    Everything a renderer interpolates — finding titles, model summaries,
    remediation hints — is data from outside this module, and square brackets
    are ordinary in all of it. Rich reads them as style tags and silently
    deletes them, which turned `pip install 'vibewithai[analysis]'` into
    `pip install 'vibewithai'` — advice that runs and does not work.

    Args:
        text: Arbitrary text.

    Returns:
        The same text, safe to pass to a rich console.
    """
    from rich.markup import escape

    return escape(text)


def ordered(result: CommandResult) -> list[Finding]:
    """Return findings ordered most severe first, then by location."""
    return sorted(result.findings, key=lambda f: (-f.severity.rank, str(f.location or "")))

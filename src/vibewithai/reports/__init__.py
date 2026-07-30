"""Render a :class:`~vibewithai.models.CommandResult` in any supported format.

Seven renderers ship, split by who reads them:

* :mod:`~vibewithai.reports.terminal` — a person, once, right now.
* :mod:`~vibewithai.reports.documents` — JSON, Markdown, HTML; output that
  outlives the run as an artifact, a pull-request comment or a dashboard.
* :mod:`~vibewithai.reports.ci` — SARIF, JUnit and GitHub workflow commands;
  output a machine parses, where a malformed file means the run reported
  nothing at all.
* :mod:`~vibewithai.reports.live` — progress as it happens, on stderr.

They are plain functions over the result object, which is the point of returning
structured data: one run feeds a developer's terminal, a CI artifact, a pull
request and a dashboard without being run again.

Adding a format is a function and one registry entry; plugins register their own
through :func:`vibewithai.plugins.register`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from vibewithai.reports.ci import render_github, render_junit, render_sarif
from vibewithai.reports.documents import render_html, render_json, render_markdown
from vibewithai.reports.terminal import render_terminal

if TYPE_CHECKING:
    from collections.abc import Callable

    from vibewithai.models import CommandResult

__all__ = [
    "FORMATS",
    "render",
    "render_github",
    "render_html",
    "render_json",
    "render_junit",
    "render_markdown",
    "render_sarif",
    "render_terminal",
]

#: Registry of non-terminal renderers, keyed by format name.
#:
#: The terminal renderer is deliberately absent: it writes to a console rather
#: than returning a string, so it cannot satisfy the same signature.
FORMATS: Final[dict[str, Callable[[CommandResult], str]]] = {
    "json": render_json,
    "markdown": render_markdown,
    "md": render_markdown,
    "html": render_html,
    # Formats a CI system already understands, so findings land in the Security
    # tab, the test report and the pull request without an integration.
    "sarif": render_sarif,
    "junit": render_junit,
    "junit-xml": render_junit,
    "github": render_github,
}


def render(result: CommandResult, fmt: str) -> str:
    """Render a result in the named format.

    Args:
        result: The result to render.
        fmt: One of ``json``, ``markdown``, ``md``, ``html``, ``sarif``,
            ``junit`` or ``github``. Case-insensitive.

    Returns:
        The rendered text.

    Raises:
        ValidationError: If ``fmt`` is not a known format.
    """
    renderer = FORMATS.get(fmt.strip().lower())
    if renderer is None:
        from vibewithai.exceptions import ValidationError

        raise ValidationError(
            "format", f"unknown format; expected one of: {', '.join(sorted(FORMATS))}", value=fmt
        )
    return renderer(result)

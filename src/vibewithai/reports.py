"""Render a :class:`~vibewithai.models.CommandResult` in various formats.

Seven renderers ship: terminal (via ``rich``), JSON, Markdown and HTML for
people, and SARIF, JUnit XML and GitHub workflow commands for pipelines. They are
plain functions over the result object, which is the point of returning
structured data — the same run feeds a developer's terminal, a CI artifact, a
PR comment and a dashboard without re-running anything.

Adding a format is adding a function and one registry entry; plugins register
their own the same way.
"""

from __future__ import annotations

import html
import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Final

from vibewithai.models import CommandResult, Finding, Severity, Status
from vibewithai.reports_ci import render_github, render_junit, render_sarif

if TYPE_CHECKING:
    from rich.console import Console

__all__ = [
    "FORMATS",
    "render",
    "render_github",
    "render_html",
    "render_json",
    "render_junit",
    "render_markdown",
    "render_sarif",
]

#: Colour per severity, shared by the terminal and HTML renderers so a report
#: reads the same in both.
_COLOURS: Final[dict[Severity, str]] = {
    Severity.CRITICAL: "bright_red",
    Severity.HIGH: "red",
    Severity.MEDIUM: "yellow",
    Severity.LOW: "cyan",
    Severity.INFO: "dim",
}

_STATUS_COLOURS: Final[dict[Status, str]] = {
    Status.SUCCESS: "green",
    Status.WARNING: "yellow",
    Status.FAILED: "red",
    Status.ERROR: "bright_red",
    Status.SKIPPED: "dim",
}

#: Findings shown before the list is summarised. Beyond this a wall of output
#: stops being read at all.
_DISPLAY_LIMIT: Final = 40


def _plain(text: str) -> str:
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


def render_json(result: CommandResult, *, indent: int | None = 2) -> str:
    """Render a result as JSON.

    Args:
        result: The result to render.
        indent: Indentation, or ``None`` for a compact single line.

    Returns:
        JSON text, safe to log — it contains no credentials.
    """
    return json.dumps(result.to_dict(), indent=indent, default=str)


def render_markdown(result: CommandResult) -> str:
    """Render a result as Markdown, suitable for a PR comment or job summary.

    Args:
        result: The result to render.

    Returns:
        Markdown text.
    """
    icon = {"success": "✅", "warning": "⚠️", "failed": "❌", "error": "🛑", "skipped": "⏭️"}
    lines = [
        f"## {icon.get(result.status.value, '•')} `vibewithai {result.command}`",
        "",
        result.summary or "_no summary_",
        "",
    ]

    facts = [f"**Status:** {result.status.value}"]
    if result.score is not None:
        facts.append(f"**Score:** {result.score}/100")
    facts.append(f"**Time:** {result.duration:.2f}s")
    if result.provider:
        facts.append(f"**Provider:** {result.provider} ({result.model})")
    if result.cost_usd is not None and result.cost_usd > 0:
        facts.append(f"**Est. cost:** ${result.cost_usd:.4f}")
    facts.append(f"**Source:** {result.source.value}")
    lines.extend([" · ".join(facts), ""])

    if result.findings:
        counts = result.counts_by_severity
        summary = " · ".join(f"{count} {name}" for name, count in counts.items() if count)
        lines.extend([f"### Findings ({len(result.findings)})", "", summary, ""])
        lines.extend(["| Severity | Location | Issue |", "|---|---|---|"])
        for finding in _ordered(result)[:_DISPLAY_LIMIT]:
            location = f"`{finding.location}`" if finding.location else "—"
            title = finding.title.replace("|", "\\|")
            lines.append(f"| {finding.severity.value} | {location} | {title} |")
        if len(result.findings) > _DISPLAY_LIMIT:
            lines.append(f"\n_…and {len(result.findings) - _DISPLAY_LIMIT} more._")
        lines.append("")

    if result.suggestions:
        lines.extend(["### Suggestions", ""])
        lines.extend(
            f"- **{s.title}** ({s.effort} effort)" + (f" — {s.rationale}" if s.rationale else "")
            for s in result.suggestions
        )
        lines.append("")

    if result.warnings:
        lines.extend(["### Warnings", ""])
        lines.extend(f"- {w}" for w in result.warnings)
        lines.append("")

    if result.artifacts:
        lines.extend(["### Generated files", ""])
        lines.extend(
            f"- `{path}` ({len(content.splitlines())} lines)"
            for path, content in result.artifacts.items()
        )
        lines.append("")

    if result.error:
        lines.extend(
            [
                "### Error",
                "",
                f"**{result.error.get('code')}** — {result.error.get('message')}",
                "",
                f"_{result.error.get('remediation')}_",
                "",
            ]
        )
    return "\n".join(lines)


def render_html(result: CommandResult) -> str:
    """Render a result as a self-contained HTML page.

    No external stylesheets or scripts, so the file works from a CI artifact
    store, an email attachment or a local ``file://`` open.

    Args:
        result: The result to render.

    Returns:
        A complete HTML document.
    """
    colours = {
        "critical": "#b91c1c",
        "high": "#dc2626",
        "medium": "#d97706",
        "low": "#0891b2",
        "info": "#6b7280",
    }
    esc = html.escape

    rows = "".join(
        f'<tr><td><span class="sev" style="background:{colours[f.severity.value]}">'
        f"{f.severity.value}</span></td>"
        f"<td><code>{esc(str(f.location) if f.location else '—')}</code></td>"
        f"<td><strong>{esc(f.title)}</strong>"
        + (f'<div class="detail">{esc(f.detail)}</div>' if f.detail else "")
        + f'<div class="src">{esc(f.source)}</div></td></tr>'
        for f in _ordered(result)[:_DISPLAY_LIMIT]
    )

    score = (
        f'<div class="metric"><div class="value">{result.score}</div>'
        f'<div class="label">score / 100</div></div>'
        if result.score is not None
        else ""
    )

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>vibewithai {esc(result.command)}</title>
<style>
  :root {{ color-scheme: light dark; --bg:#fff; --fg:#111827; --muted:#6b7280;
           --line:#e5e7eb; --card:#f9fafb; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg:#0b0f19; --fg:#e5e7eb; --muted:#9ca3af; --line:#1f2937; --card:#111827; }}
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:2rem 1.25rem; background:var(--bg); color:var(--fg);
          font:15px/1.6 ui-sans-serif,system-ui,-apple-system,Segoe UI,sans-serif; }}
  main {{ max-width:60rem; margin:0 auto; }}
  h1 {{ font-size:1.5rem; margin:0 0 .25rem; }}
  .summary {{ color:var(--muted); margin-bottom:1.5rem; }}
  .metrics {{ display:flex; gap:1rem; flex-wrap:wrap; margin-bottom:2rem; }}
  .metric {{ background:var(--card); border:1px solid var(--line); border-radius:.5rem;
             padding:.75rem 1.25rem; min-width:7rem; }}
  .value {{ font-size:1.5rem; font-weight:600; }}
  .label {{ font-size:.75rem; color:var(--muted); text-transform:uppercase;
            letter-spacing:.04em; }}
  .table-wrap {{ overflow-x:auto; border:1px solid var(--line); border-radius:.5rem; }}
  table {{ border-collapse:collapse; width:100%; min-width:34rem; }}
  th, td {{ text-align:left; padding:.6rem .75rem; border-bottom:1px solid var(--line);
            vertical-align:top; }}
  th {{ font-size:.75rem; text-transform:uppercase; color:var(--muted);
        letter-spacing:.04em; }}
  tr:last-child td {{ border-bottom:none; }}
  code {{ font:13px ui-monospace,SFMono-Regular,Menlo,monospace; }}
  .sev {{ color:#fff; padding:.1rem .5rem; border-radius:.25rem; font-size:.72rem;
          text-transform:uppercase; letter-spacing:.03em; white-space:nowrap; }}
  .detail {{ color:var(--muted); font-size:.875rem; margin-top:.25rem; }}
  .src {{ color:var(--muted); font-size:.72rem; margin-top:.25rem; }}
  footer {{ margin-top:2rem; color:var(--muted); font-size:.8rem; }}
</style></head>
<body><main>
  <h1>vibewithai {esc(result.command)}</h1>
  <p class="summary">{esc(result.summary or "no summary")}</p>
  <div class="metrics">
    <div class="metric"><div class="value">{esc(result.status.value)}</div>
      <div class="label">status</div></div>
    {score}
    <div class="metric"><div class="value">{len(result.findings)}</div>
      <div class="label">findings</div></div>
    <div class="metric"><div class="value">{result.execution_time:.2f}s</div>
      <div class="label">duration</div></div>
  </div>
  <div class="table-wrap"><table>
    <thead><tr><th>Severity</th><th>Location</th><th>Issue</th></tr></thead>
    <tbody>{rows or '<tr><td colspan="3">No findings.</td></tr>'}</tbody>
  </table></div>
  <footer>Generated by vibewithai
    {f"· {esc(result.provider)} / {esc(result.model or '')}" if result.provider else ""}
    · {esc(result.created_at.isoformat(timespec="seconds"))}</footer>
</main></body></html>
"""


def render_terminal(result: CommandResult, console: Console, *, verbose: bool = False) -> None:
    """Print a result to the terminal with colour and structure.

    Composed from one function per section so each stays readable and can be
    reused by a caller that wants only part of the report.

    Args:
        result: The result to render.
        console: Destination console.
        verbose: Include finding details.
    """
    _print_header(result, console)
    _print_findings(result, console, verbose=verbose)
    _print_suggestions(result, console)
    _print_artifacts(result, console)
    _print_error(result, console)
    _print_warnings(result, console)
    console.print(f"\n[dim]{' · '.join(_footer_parts(result))}[/]")


def _print_header(result: CommandResult, console: Console) -> None:
    """Print the status panel carrying the summary and score."""
    from rich.panel import Panel

    colour = _STATUS_COLOURS.get(result.status, "white")
    header = f"[bold {colour}]{result.status.value.upper()}[/] · {result.command}"
    if result.score is not None:
        header += f" · score [bold]{result.score}[/]/100"
    console.print(Panel(_plain(result.summary) or "no summary", title=header, border_style=colour))


def _print_findings(result: CommandResult, console: Console, *, verbose: bool) -> None:
    """Print the findings table, most severe first."""
    from rich.table import Table

    if not result.findings:
        return

    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("severity", width=9)
    table.add_column("location", overflow="fold", max_width=42)
    table.add_column("issue", overflow="fold")
    for finding in _ordered(result)[:_DISPLAY_LIMIT]:
        style = _COLOURS[finding.severity]
        detail = f"\n[dim]{_plain(finding.detail[:200])}[/]" if verbose and finding.detail else ""
        table.add_row(
            f"[{style}]{finding.severity.value}[/]",
            _plain(str(finding.location or "—")),
            f"{_plain(finding.title)}{detail}",
        )
    console.print(table)
    if len(result.findings) > _DISPLAY_LIMIT:
        console.print(f"[dim]…and {len(result.findings) - _DISPLAY_LIMIT} more[/]")


def _print_suggestions(result: CommandResult, console: Console) -> None:
    """Print recommended follow-up actions."""
    if not result.suggestions:
        return
    console.print("\n[bold]Suggestions[/]")
    for suggestion in result.suggestions:
        console.print(f"  [cyan]•[/] {_plain(suggestion.title)} [dim]({suggestion.effort})[/]")


def _print_artifacts(result: CommandResult, console: Console) -> None:
    """List generated files, and say plainly whether they were written."""
    if not result.artifacts:
        return
    console.print("\n[bold]Generated files[/]")
    for path, content in result.artifacts.items():
        console.print(f"  [green]•[/] {_plain(path)} [dim]({len(content.splitlines())} lines)[/]")
    if not result.metadata.get("artifacts_written"):
        console.print("[dim]  Not written. Re-run with --yes to apply.[/]")


def _print_error(result: CommandResult, console: Console) -> None:
    """Print the error and its remediation hint."""
    if not result.error:
        return
    console.print(f"\n[bold red]error[/] {_plain(str(result.error.get('message', '')))}")
    console.print(f"[dim]hint:[/] {_plain(str(result.error.get('remediation', '')))}")


def _print_warnings(result: CommandResult, console: Console) -> None:
    """Print non-fatal problems encountered during the run."""
    if not result.warnings:
        return
    console.print()
    for warning in result.warnings:
        console.print(f"[yellow]![/] [dim]{_plain(warning)}[/]")


def _footer_parts(result: CommandResult) -> list[str]:
    """Build the provenance footer: timing, provider, tokens, cost, source."""
    parts = [f"{result.duration:.2f}s"]
    if result.provider:
        parts.append(f"{result.provider}/{result.model}")
    if result.usage.total_tokens:
        parts.append(f"{result.usage.total_tokens} tokens")
    if result.cost_usd:
        parts.append(f"~${result.cost_usd:.4f}")
    if result.cache_hit:
        parts.append("cached")
    parts.append(str(result.source.value))
    return parts


def _ordered(result: CommandResult) -> list[Finding]:
    """Return findings ordered most severe first, then by location."""
    return sorted(result.findings, key=lambda f: (-f.severity.rank, str(f.location or "")))


#: Registry of non-terminal renderers, keyed by format name.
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
            ``junit`` or ``github``.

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

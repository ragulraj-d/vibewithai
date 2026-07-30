"""The interactive renderer: a result, read once, by a person.

Optimised for a different thing than the document renderers — the reader is
scanning for what to do next, not archiving the run. Findings are ordered by
severity and truncated, because a wall of output stops being read at all.

Everything interpolated here is escaped: titles, summaries and remediation come
from analyzers and models, and rich reads square brackets as style syntax.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vibewithai.reports._shared import COLOURS, DISPLAY_LIMIT, STATUS_COLOURS, ordered, plain

if TYPE_CHECKING:
    from rich.console import Console

    from vibewithai.models import CommandResult

__all__ = ["render_terminal"]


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

    colour = STATUS_COLOURS.get(result.status, "white")
    header = f"[bold {colour}]{result.status.value.upper()}[/] · {result.command}"
    if result.score is not None:
        header += f" · score [bold]{result.score}[/]/100"
    console.print(Panel(plain(result.summary) or "no summary", title=header, border_style=colour))


def _print_findings(result: CommandResult, console: Console, *, verbose: bool) -> None:
    """Print the findings table, most severe first."""
    from rich.table import Table

    if not result.findings:
        return

    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("severity", width=9)
    table.add_column("location", overflow="fold", max_width=42)
    table.add_column("issue", overflow="fold")
    for finding in ordered(result)[:DISPLAY_LIMIT]:
        style = COLOURS[finding.severity]
        detail = f"\n[dim]{plain(finding.detail[:200])}[/]" if verbose and finding.detail else ""
        table.add_row(
            f"[{style}]{finding.severity.value}[/]",
            plain(str(finding.location or "—")),
            f"{plain(finding.title)}{detail}",
        )
    console.print(table)
    if len(result.findings) > DISPLAY_LIMIT:
        console.print(f"[dim]…and {len(result.findings) - DISPLAY_LIMIT} more[/]")


def _print_suggestions(result: CommandResult, console: Console) -> None:
    """Print recommended follow-up actions."""
    if not result.suggestions:
        return
    console.print("\n[bold]Suggestions[/]")
    for suggestion in result.suggestions:
        console.print(f"  [cyan]•[/] {plain(suggestion.title)} [dim]({suggestion.effort})[/]")


def _print_artifacts(result: CommandResult, console: Console) -> None:
    """List generated files, and say plainly whether they were written."""
    if not result.artifacts:
        return
    console.print("\n[bold]Generated files[/]")
    for path, content in result.artifacts.items():
        console.print(f"  [green]•[/] {plain(path)} [dim]({len(content.splitlines())} lines)[/]")
    if not result.metadata.get("artifacts_written"):
        console.print("[dim]  Not written. Re-run with --yes to apply.[/]")


def _print_error(result: CommandResult, console: Console) -> None:
    """Print the error and its remediation hint."""
    if not result.error:
        return
    console.print(f"\n[bold red]error[/] {plain(str(result.error.get('message', '')))}")
    console.print(f"[dim]hint:[/] {plain(str(result.error.get('remediation', '')))}")


def _print_warnings(result: CommandResult, console: Console) -> None:
    """Print non-fatal problems encountered during the run."""
    if not result.warnings:
        return
    console.print()
    for warning in result.warnings:
        console.print(f"[yellow]![/] [dim]{plain(warning)}[/]")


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

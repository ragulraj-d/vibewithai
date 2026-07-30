"""Command-line interface for ``vibewithai``.

The CLI is a thin renderer over the SDK: it parses arguments, calls the same
public functions a library user would, and formats the returned
:class:`~vibewithai.models.CommandResult`. No analysis logic lives here, which is
what keeps the terminal, CI and future IDE integrations behaviourally identical.

Commands are grouped by what someone is trying to do:

* :mod:`~vibewithai.cli.analysis` — inspect code, get findings back.
* :mod:`~vibewithai.cli.generation` — produce fixes, files and messages.
* :mod:`~vibewithai.cli.onboarding` — set up, log in, diagnose.
* :mod:`~vibewithai.cli.inspection` — read back resolved configuration and cache.

Importing this module registers all of them. Every import *inside* a command is
deferred, so ``vibewithai --version`` and shell completion stay fast — the
analysis stack loads only when a command that needs it actually runs.

Exit codes follow :attr:`~vibewithai.models.Status.exit_code`:

======  ==================================================
``0``   success, or findings below the failure threshold
``1``   findings at or above the failure threshold
``2``   execution error (bad config, provider failure)
======  ==================================================
"""

from __future__ import annotations

import sys
from typing import Annotated

import typer
from rich.panel import Panel
from rich.table import Table

# Importing each module is what registers its commands with the Typer app. They
# are imported for that side effect and re-exported so that `from vibewithai.cli
# import check` keeps working for anyone who was doing it.
from vibewithai.cli import analysis, generation, inspection, onboarding  # noqa: F401
from vibewithai.cli._shared import _version_callback, app, err, out
from vibewithai.exceptions import VibeError

__all__ = ["app", "main"]


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="Enable debug logging on stderr.")
    ] = False,
    quiet: Annotated[
        bool, typer.Option("--quiet", "-q", help="Suppress all logging except errors.")
    ] = False,
    log_json: Annotated[bool, typer.Option("--log-json", help="Emit logs as JSON lines.")] = False,
    version: Annotated[
        bool,
        typer.Option("--version", callback=_version_callback, is_eager=True, help="Show version."),
    ] = False,
) -> None:
    """Configure logging, and show the welcome screen when run with no command.

    Args:
        ctx: Typer context, used to detect a bare invocation.
        verbose: Emit debug-level logs.
        quiet: Emit only errors. Wins over ``verbose``, since the more
            restrictive intent is the safer interpretation.
        log_json: Use the JSON formatter.
        version: Handled eagerly by :func:`_version_callback`.
    """
    del version
    from vibewithai.core import LogFormat, LogLevel, configure_logging

    level = LogLevel.ERROR if quiet else (LogLevel.DEBUG if verbose else LogLevel.WARNING)
    configure_logging(level=level, fmt=LogFormat.JSON if log_json else LogFormat.TEXT)

    # Live progress renders on stderr, so it is safe for every output format:
    # `--format json | jq` reads stdout, which this never touches. The sink
    # disables itself when stderr is not a terminal, keeping CI logs clean.
    if not quiet and not log_json:
        from vibewithai.events import subscribe
        from vibewithai.reports.live import RichProgressSink

        subscribe(RichProgressSink())

    if ctx.invoked_subcommand is None:
        _welcome()


def _welcome() -> None:
    """Show the first-run welcome screen with detected environment and next steps."""
    from vibewithai.config import CredentialStore, find_project_root
    from vibewithai.core import runtime_info

    out.print(
        Panel(
            "[bold]The Intelligent Developer SDK for Python[/]\n\n"
            "AI that performs engineering tasks — not a chat box.",
            title="[bold cyan]Welcome to vibewithai[/] 🚀",
            border_style="cyan",
        )
    )

    info_data = runtime_info()
    providers_found = CredentialStore().providers()
    root_dir = find_project_root()

    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column(style="dim", width=12)
    table.add_column()
    table.add_row("python", str(info_data["python"]))
    table.add_row("platform", f"{info_data['platform']} {info_data['machine']}")
    table.add_row("project", str(root_dir))
    backends = ", ".join(n for n, ok in info_data["optional_backends"].items() if ok) or "none"
    table.add_row("analyzers", backends)
    table.add_row(
        "providers",
        (
            f"[green]{', '.join(providers_found)}[/]"
            if providers_found
            else "[yellow]none configured[/]"
        ),
    )
    out.print(table)

    out.print("\n[bold]Next steps[/]")
    if not providers_found:
        out.print("  [cyan]1.[/] [bold]vibewithai init[/]     guided setup")
        out.print("  [cyan]2.[/] [bold]vibewithai check[/]    analyse this project")
    else:
        out.print("  [cyan]•[/] [bold]vibewithai check[/]     full quality check")
        out.print("  [cyan]•[/] [bold]vibewithai review[/]    pull-request style review")
        out.print("  [cyan]•[/] [bold]vibewithai security[/]  vulnerability audit")
    out.print("\n[dim]vibewithai --help for everything · vibewithai doctor to diagnose[/]")


def main() -> None:
    """Console-script entry point.

    Translates any uncaught :class:`~vibewithai.exceptions.VibeError` into a
    remediation hint and exit code 2, and a keyboard interrupt into the
    conventional 130 — so the CLI never shows a raw traceback for an expected
    failure.
    """
    try:
        app()
    except VibeError as exc:  # pragma: no cover - exercised via subprocess tests
        err.print(f"[bold red]error[/bold red] {exc.message}")
        err.print(f"[dim]hint:[/dim] {exc.remediation}")
        sys.exit(2)
    except KeyboardInterrupt:  # pragma: no cover
        err.print("\n[yellow]interrupted[/yellow]")
        sys.exit(130)


if __name__ == "__main__":  # pragma: no cover
    main()

"""The pieces every CLI module needs: the app, the consoles, the options.

The CLI is a thin renderer over the SDK: it parses arguments, calls the same
public functions a library user would, and formats the returned
:class:`~vibewithai.models.CommandResult`. No analysis logic lives here, which is
what keeps the terminal, CI and future IDE integrations behaviourally identical.

Every import inside a command is deferred, so ``vibewithai --version`` and shell
completion stay fast — the analysis stack is loaded only when a command that
needs it actually runs.

Exit codes follow :attr:`~vibewithai.models.Status.exit_code`:

======  ==================================================
``0``   success, or findings below the failure threshold
``1``   findings at or above the failure threshold
``2``   execution error (bad config, provider failure)
======  ==================================================
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NoReturn

import typer
from rich.console import Console
from rich.markup import escape

from vibewithai.__about__ import __version__
from vibewithai.exceptions import VibeError

if TYPE_CHECKING:
    from vibewithai.config import Config
    from vibewithai.models import CommandResult

__all__ = ["app", "cache_app", "config_app", "err", "out"]

app = typer.Typer(
    name="vibewithai",
    help="The intelligent developer SDK for Python — AI that does engineering tasks.",
    add_completion=True,
    no_args_is_help=False,
    rich_markup_mode="rich",
)
config_app = typer.Typer(
    name="config", help="Inspect resolved configuration.", no_args_is_help=True
)
cache_app = typer.Typer(
    name="cache", help="Inspect and clear the local cache.", no_args_is_help=True
)
app.add_typer(config_app)
app.add_typer(cache_app)

#: stdout carries machine-readable output; diagnostics go to stderr so that
#: `vibewithai check --format json | jq` is never polluted by log lines.
out = Console()
err = Console(stderr=True)

#: Permission bits a credentials file must have: readable by its owner only.
_OWNER_ONLY = 0o600


def _fail(error: VibeError) -> NoReturn:
    """Render a library error with its remediation hint and exit with code 2."""
    err.print(f"[bold red]error[/bold red] {error.message}")
    err.print(f"[dim]hint:[/dim] {error.remediation}")
    raise typer.Exit(code=2)


def _version_callback(value: bool) -> None:
    """Print the version and exit, for ``--version``."""
    if value:
        out.print(f"vibewithai {__version__}")
        raise typer.Exit


# --------------------------------------------------------------------------- #
# Shared option handling
# --------------------------------------------------------------------------- #

ProjectOpt = Annotated[
    Path | None, typer.Option("--project-root", "-C", help="Project directory to analyse.")
]
FormatOpt = Annotated[
    str,
    typer.Option(
        "--format",
        "-f",
        help="Output: terminal, json, markdown, html, sarif, junit or github.",
    ),
]
FailOnOpt = Annotated[
    str | None,
    typer.Option("--fail-on", help="Minimum severity that exits non-zero (default: high)."),
]
OfflineOpt = Annotated[bool, typer.Option("--offline", help="Local analysis only; no network.")]
ProviderOpt = Annotated[str | None, typer.Option("--provider", help="Force a specific provider.")]
DetailsOpt = Annotated[bool, typer.Option("--details", help="Show full finding details.")]
ApplyOpt = Annotated[bool, typer.Option("--yes", "-y", help="Write generated files to disk.")]
TargetArg = Annotated[Path | None, typer.Argument(help="File to operate on.")]
ChangedOnlyOpt = Annotated[
    bool, typer.Option("--changed-only", help="Analyse files changed from HEAD only.")
]


def _scope(
    project_root: Path | None = None,
    fail_on: str | None = None,
    offline: bool = False,
) -> Config:
    """Resolve the configuration for a command invocation.

    Args:
        project_root: Project to analyse.
        fail_on: Minimum severity that should fail the run.
        offline: Disable all network access.

    Returns:
        The resolved configuration.
    """
    from dataclasses import replace

    from vibewithai.config import load_config
    from vibewithai.models import Severity

    try:
        config = load_config(project_root=project_root, offline=offline or None)
        if fail_on:
            severity = Severity(fail_on.strip().lower())
            config = config.with_overrides(
                analysis=replace(config.analysis, blocking_severity=severity)
            )
    except ValueError as exc:
        valid = ", ".join(s.value for s in Severity)
        err.print(f"[bold red]error[/bold red] invalid --fail-on value: {fail_on!r}")
        err.print(f"[dim]hint:[/dim] use one of: {valid}")
        raise typer.Exit(code=2) from exc
    except VibeError as exc:
        _fail(exc)
    return config


def _emit(result: CommandResult, fmt: str, details: bool = False) -> NoReturn:
    """Render a result in the requested format and exit with its code.

    Args:
        result: The result to render.
        fmt: Output format.
        details: Include finding details in terminal output.
    """
    from vibewithai.reports import render, render_terminal

    if fmt in {"terminal", "text", ""}:
        render_terminal(result, out, verbose=details)
    else:
        try:
            rendered = render(result, fmt)
        except VibeError as exc:
            _fail(exc)
        # Written straight to stdout, not through rich: Console soft-wraps at the
        # terminal width, which inserts newlines inside JSON strings and breaks
        # `vibewithai check --format json | jq`.
        sys.stdout.write(rendered)
        if not rendered.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
    raise typer.Exit(code=result.exit_code)


def _emit_stream(
    question: str,
    *,
    target: Path | None,
    config: Config | None,
    provider: str | None,
) -> NoReturn:
    """Print an answer as it is written, then exit with its code.

    Written straight to stdout rather than through rich: the text arrives in
    fragments that do not respect word boundaries, and a Console would try to
    wrap each one independently, breaking words mid-token.

    Args:
        question: What to ask.
        target: File to focus on.
        config: Active configuration.
        provider: Force a specific provider.
    """
    from vibewithai.commands import stream as run

    with run(question, target=target, config=config, provider=provider) as answer:
        for chunk in answer:
            sys.stdout.write(chunk.text)
            sys.stdout.flush()
    sys.stdout.write("\n")

    result = answer.result
    if result.error:
        _fail_result(result)
    raise typer.Exit(code=result.exit_code)


def _fail_result(result: CommandResult) -> None:
    """Print a failed result's error to stderr."""
    error = result.error or {}
    err.print(f"[red]Error:[/red] {escape(str(error.get('message', result.summary)))}")
    remediation = error.get("remediation")
    if remediation:
        err.print(f"[dim]{escape(str(remediation))}[/dim]")


def _changed_paths(project_root: Path) -> list[str]:
    """Return paths changed from ``HEAD`` without treating git output as shell input."""
    try:
        completed = subprocess.run(
            ["git", "diff", "--name-only", "HEAD"],  # noqa: S607 - git is resolved from PATH.
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        _fail(
            VibeError(
                "Could not determine changed files.",
                remediation="Install git and run --changed-only inside a Git repository.",
                cause=exc,
            )
        )
    if completed.returncode != 0:
        _fail(
            VibeError(
                "Could not determine changed files.",
                remediation="Run --changed-only inside a Git repository with a valid HEAD commit.",
            )
        )
    return [line for line in completed.stdout.splitlines() if line.endswith(".py")]

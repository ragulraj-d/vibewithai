"""Command-line interface for ``vibewithai``.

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

import json
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NoReturn

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from vibewithai.__about__ import __version__
from vibewithai.exceptions import VibeError

if TYPE_CHECKING:
    from vibewithai.config import Config
    from vibewithai.models import CommandResult

__all__ = ["app", "main"]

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
        from vibewithai.reports_live import RichProgressSink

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
    err.print(f"[red]Error:[/red] {error.get('message', result.summary)}")
    remediation = error.get("remediation")
    if remediation:
        err.print(f"[dim]{remediation}[/dim]")


# --------------------------------------------------------------------------- #
# Analysis commands
# --------------------------------------------------------------------------- #


@app.command()
def check(
    target: TargetArg = None,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    fail_on: FailOnOpt = None,
    offline: OfflineOpt = False,
    provider: ProviderOpt = None,
    details: DetailsOpt = False,
    changed_only: ChangedOnlyOpt = False,
) -> None:
    """Run a full quality check over the project."""
    from vibewithai.commands import check as run

    config = _scope(project_root, fail_on, offline)
    paths = _changed_paths(config.project_root) if changed_only else None
    _emit(run(target, config=config, provider=provider, paths=paths), fmt, details)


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


@app.command()
def review(
    target: TargetArg = None,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    fail_on: FailOnOpt = None,
    offline: OfflineOpt = False,
    provider: ProviderOpt = None,
    details: DetailsOpt = False,
    changed_only: ChangedOnlyOpt = False,
) -> None:
    """Review code the way a senior engineer would in a pull request."""
    from vibewithai.commands import review as run

    config = _scope(project_root, fail_on, offline)
    paths = _changed_paths(config.project_root) if changed_only else None
    _emit(run(target, config=config, provider=provider, paths=paths), fmt, details)


@app.command()
def security(
    target: TargetArg = None,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    fail_on: FailOnOpt = None,
    offline: OfflineOpt = False,
    provider: ProviderOpt = None,
    details: DetailsOpt = False,
    changed_only: ChangedOnlyOpt = False,
) -> None:
    """Audit the project for security vulnerabilities."""
    from vibewithai.commands import security as run

    config = _scope(project_root, fail_on, offline)
    paths = _changed_paths(config.project_root) if changed_only else None
    _emit(run(target, config=config, provider=provider, paths=paths), fmt, details)


@app.command()
def optimize(
    target: TargetArg = None,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    fail_on: FailOnOpt = None,
    offline: OfflineOpt = False,
    provider: ProviderOpt = None,
    details: DetailsOpt = False,
) -> None:
    """Find performance problems worth fixing."""
    from vibewithai.commands import optimize as run

    config = _scope(project_root, fail_on, offline)
    _emit(run(target, config=config, provider=provider), fmt, details)


@app.command()
def explain(
    target: Annotated[Path, typer.Argument(help="File to explain.")],
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    provider: ProviderOpt = None,
) -> None:
    """Explain what a file does and why."""
    from vibewithai.commands import explain as run

    _emit(run(target, config=_scope(project_root), provider=provider), fmt, details=True)


@app.command()
def debug(
    error_message: Annotated[str, typer.Argument(help="The error message or symptom.")],
    target: Annotated[Path | None, typer.Option("--file", help="File to inspect.")] = None,
    trace: Annotated[
        Path | None, typer.Option("--traceback", help="File containing the stack trace.")
    ] = None,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    provider: ProviderOpt = None,
) -> None:
    """Diagnose a bug from an error message or stack trace."""
    from vibewithai.commands import debug as run

    traceback_text = None
    if trace is not None:
        try:
            traceback_text = trace.read_text(encoding="utf-8")
        except OSError as exc:
            err.print(f"[bold red]error[/bold red] cannot read {trace}: {exc}")
            raise typer.Exit(code=2) from exc
    result = run(
        error_message,
        target=target,
        traceback=traceback_text,
        config=_scope(project_root),
        provider=provider,
    )
    _emit(result, fmt, details=True)


@app.command()
def deploy(
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    fail_on: FailOnOpt = None,
    offline: OfflineOpt = False,
    provider: ProviderOpt = None,
    details: DetailsOpt = False,
) -> None:
    """Assess production readiness. Deploys nothing."""
    from vibewithai.commands import deploy as run

    _emit(run(config=_scope(project_root, fail_on, offline), provider=provider), fmt, details)


@app.command()
def coverage(
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    minimum: Annotated[float, typer.Option("--min", help="Minimum acceptable coverage.")] = 80.0,
) -> None:
    """Measure test coverage by running the project's test suite."""
    from vibewithai.commands import coverage as run

    _emit(run(config=_scope(project_root), min_percent=minimum), fmt)


# --------------------------------------------------------------------------- #
# Transformation and generation
# --------------------------------------------------------------------------- #


@app.command()
def fix(
    target: TargetArg = None,
    write: ApplyOpt = False,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    provider: ProviderOpt = None,
) -> None:
    """Propose fixes. Nothing is written without --yes."""
    from vibewithai.commands import fix as run

    result = run(target, apply=write, config=_scope(project_root), provider=provider)
    _emit(result, fmt, details=True)


@app.command()
def refactor(
    target: Annotated[Path, typer.Argument(help="File to refactor.")],
    write: ApplyOpt = False,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    provider: ProviderOpt = None,
) -> None:
    """Restructure code for clarity, preserving behaviour."""
    from vibewithai.commands import refactor as run

    result = run(target, apply=write, config=_scope(project_root), provider=provider)
    _emit(result, fmt, details=True)


@app.command()
def comment(
    target: Annotated[Path, typer.Argument(help="File to annotate.")],
    write: ApplyOpt = False,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    provider: ProviderOpt = None,
) -> None:
    """Add docstrings and explanatory comments."""
    from vibewithai.commands import comment as run

    result = run(target, apply=write, config=_scope(project_root), provider=provider)
    _emit(result, fmt, details=True)


@app.command()
def document(
    target: TargetArg = None,
    write: ApplyOpt = False,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    provider: ProviderOpt = None,
) -> None:
    """Generate API reference documentation."""
    from vibewithai.commands import document as run

    result = run(target, apply=write, config=_scope(project_root), provider=provider)
    _emit(result, fmt, details=True)


@app.command()
def readme(
    write: ApplyOpt = False,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    provider: ProviderOpt = None,
) -> None:
    """Generate a project README."""
    from vibewithai.commands import readme as run

    _emit(run(apply=write, config=_scope(project_root), provider=provider), fmt, details=True)


@app.command()
def test(
    target: TargetArg = None,
    write: ApplyOpt = False,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    provider: ProviderOpt = None,
) -> None:
    """Generate pytest tests."""
    from vibewithai.commands import test as run

    result = run(target, apply=write, config=_scope(project_root), provider=provider)
    _emit(result, fmt, details=True)


@app.command()
def generate(
    description: Annotated[str, typer.Argument(help="What to build, in plain language.")],
    write: ApplyOpt = False,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    provider: ProviderOpt = None,
) -> None:
    """Generate new code from a description. Never executes it."""
    from vibewithai.commands import generate as run

    result = run(description, apply=write, config=_scope(project_root), provider=provider)
    _emit(result, fmt, details=True)


@app.command()
def ask(
    question: Annotated[str, typer.Argument(help="What you want to know.")],
    target: Annotated[Path | None, typer.Option("--file", help="File to focus on.")] = None,
    stream: Annotated[
        bool, typer.Option("--stream", help="Print the answer as it is written.")
    ] = False,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    provider: ProviderOpt = None,
) -> None:
    """Ask a question about the project."""
    config = _scope(project_root)
    if stream:
        _emit_stream(question, target=target, config=config, provider=provider)

    from vibewithai.commands import ask as run

    result = run(question, target=target, config=config, provider=provider)
    _emit(result, fmt, details=True)


@app.command(name="commit")
def commit_cmd(
    write: Annotated[
        bool, typer.Option("--yes", "-y", help="Write to .git/COMMIT_EDITMSG.")
    ] = False,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    provider: ProviderOpt = None,
) -> None:
    """Write a commit message for the staged changes."""
    from vibewithai.commands import commit as run

    _emit(run(apply=write, config=_scope(project_root), provider=provider), fmt, details=True)


@app.command(name="changelog")
def changelog_cmd(
    since: Annotated[str | None, typer.Option("--since", help="Start ref, e.g. v1.2.0.")] = None,
    write: ApplyOpt = False,
    project_root: ProjectOpt = None,
    fmt: FormatOpt = "terminal",
    provider: ProviderOpt = None,
) -> None:
    """Generate a changelog entry from commit history."""
    from vibewithai.commands import changelog as run

    result = run(since=since, apply=write, config=_scope(project_root), provider=provider)
    _emit(result, fmt, details=True)


# --------------------------------------------------------------------------- #
# Setup, authentication and diagnostics
# --------------------------------------------------------------------------- #


@app.command()
def init() -> None:
    """Set up vibewithai interactively.

    Detects the environment, offers cloud or local AI, validates the credential
    immediately, and stores it securely. Safe to re-run.
    """
    from vibewithai.auth import login as do_login
    from vibewithai.config import CredentialStore, find_project_root
    from vibewithai.core import runtime_info
    from vibewithai.scanner import scan_project

    out.print(
        Panel(
            "[bold]Let's get everything ready.[/]",
            title="[bold cyan]vibewithai setup[/] 🚀",
            border_style="cyan",
        )
    )

    data = runtime_info()
    out.print(f"\n[bold]Environment[/]\n  python {data['python']} on {data['platform']}")
    backends = [n for n, ok in data["optional_backends"].items() if ok]
    out.print(
        "  analyzers: "
        + (", ".join(backends) if backends else "none — pip install 'vibewithai[analysis]'")
    )

    try:
        project = scan_project(find_project_root())
        out.print(
            f"\n[bold]Project detected[/]\n"
            f"  path      {project.root}\n"
            f"  files     {project.total_files} Python modules, {project.total_lines} lines\n"
            f"  framework {project.primary_framework or 'general Python'}\n"
            f"  tests     {len(project.test_modules)} test modules"
        )
    except VibeError as exc:
        out.print(f"[yellow]could not scan the project: {exc.message}[/]")

    existing = CredentialStore().providers()
    if existing:
        out.print(f"\n[green]Already configured:[/] {', '.join(existing)}")
        if not typer.confirm("Add or replace a provider?", default=False):
            _finish_setup()
            return

    out.print("\n[bold]How do you want to run AI?[/]")
    out.print("  [cyan]1[/] Cloud provider  — paste an API key (OpenAI, Claude, Gemini, …)")
    out.print("  [cyan]2[/] Local Ollama    — no key, runs on this machine")
    out.print("  [cyan]3[/] Configure later — static analysis works without AI")
    choice = typer.prompt("\nChoice", default="1").strip()

    if choice == "3":
        out.print("\n[dim]Skipped. Static analysis still works: run `vibewithai check`.[/]")
    elif choice == "2":
        out.print("\n[dim]Checking for a local Ollama…[/]")
        result = do_login()
        if result.ok and result.active == "ollama":
            out.print(f"[green]✓[/] Using local Ollama with model [bold]{result.model}[/].")
        else:
            out.print("[yellow]✗[/] No local Ollama found at http://localhost:11434")
            out.print("[dim]  Install from https://ollama.com, then run `ollama serve`.[/]")
    else:
        key = typer.prompt(
            "\nPaste your API key (or press Enter to skip)",
            hide_input=True,
            default="",
            show_default=False,
        ).strip()
        if key:
            out.print("[dim]Detecting provider and verifying…[/]")
            _report_login(do_login(key, save=True))
        else:
            out.print("[yellow]No key entered; skipping.[/]")

    _finish_setup()


def _report_login(result: object) -> None:
    """Print the outcome of a login attempt in friendly, actionable terms."""
    from vibewithai.auth import AuthResult

    assert isinstance(result, AuthResult)  # noqa: S101 - internal invariant
    if result.ok:
        out.print(
            f"[green]✓[/] Connected to [bold]{result.active}[/] using [bold]{result.model}[/]."
        )
        out.print("[dim]  Stored in your user config directory with mode 0600.[/]")
        return

    out.print("\n[bold red]Your API key could not be verified.[/]\n")
    out.print("Possible reasons:\n")
    out.print("  • The key is invalid, expired, or revoked")
    out.print("  • No internet connection, or a proxy is blocking access")
    out.print("  • The provider is temporarily unavailable\n")
    for attempt in result.attempted[:4]:
        out.print(f"  [dim]tried {attempt.label}: {attempt.error}[/]")
    out.print("\nRun [bold]vibewithai init[/] to try again.")


def _finish_setup() -> None:
    """Print the closing suggestions for the setup wizard."""
    out.print("\n[bold]You're ready.[/] Try:\n")
    out.print("  [bold]vibewithai check[/]      full quality check")
    out.print("  [bold]vibewithai review[/]     pull-request style review")
    out.print("  [bold]vibewithai security[/]   vulnerability audit")
    out.print("\nOr from Python:\n")
    out.print("  [dim]import vibewithai[/]")
    out.print("  [dim]result = vibewithai.check()[/]")
    out.print("  [dim]print(result.score, result.summary)[/]")


@app.command()
def login(
    api_keys: Annotated[list[str] | None, typer.Argument(help="API keys, in any order.")] = None,
    provider: ProviderOpt = None,
    save: Annotated[bool, typer.Option("--save/--no-save", help="Store keys securely.")] = True,
) -> None:
    """Authenticate with one or more AI providers.

    Providers are detected from the key shape; you never name them. With no
    arguments, credentials are read from the environment and stored config, then
    a local Ollama is tried.
    """
    from vibewithai.auth import login as do_login

    keys = list(api_keys or [])
    if not keys and not sys.stdin.isatty():
        keys = [line.strip() for line in sys.stdin if line.strip()]

    result = do_login(*keys, provider=provider, save=save)
    for attempt in result.attempted:
        mark = "[green]✓[/]" if attempt.verified else "[red]✗[/]"
        detail = f" [dim]({attempt.error})[/]" if attempt.error else ""
        out.print(f"  {mark} {attempt.label} [dim]{attempt.key_hint}[/]{detail}")

    if result.ok:
        out.print(f"\n[green]Connected to [bold]{result.active}[/] using {result.model}.[/]")
        if len(result.verified) > 1:
            out.print(f"[dim]Fallbacks ready: {', '.join(result.verified[1:])}[/]")
        return

    err.print("\n[bold red]Could not verify any credential.[/]")
    err.print("[dim]hint:[/] run `vibewithai init` for guided setup.")
    raise typer.Exit(code=2)


@app.command()
def logout(
    purge: Annotated[bool, typer.Option("--purge", help="Also delete stored credentials.")] = False,
) -> None:
    """Forget credentials for this session, and optionally from disk."""
    from vibewithai.auth import logout as do_logout
    from vibewithai.config import CredentialStore

    do_logout()
    if purge:
        store = CredentialStore()
        removed = [name for name in store.providers() if store.delete(name)]
        out.print(f"[green]Removed {len(removed)} stored credential(s).[/]")
    else:
        out.print("[green]Session credentials cleared.[/]")
        out.print("[dim]Stored credentials remain; use --purge to delete them.[/]")


@app.command()
def doctor() -> None:
    """Diagnose the installation and report anything that needs attention."""
    import os
    import stat as stat_module

    from vibewithai.config import CredentialStore, cache_dir, credentials_file, find_project_config
    from vibewithai.core import runtime_info
    from vibewithai.core.runtime import MINIMUM_PYTHON

    out.print("[bold]vibewithai doctor[/]\n")
    data = runtime_info()
    problems: list[str] = []

    def report(ok: bool, label: str, detail: str, fix_hint: str = "") -> None:
        out.print(f"  {'[green]✓[/]' if ok else '[yellow]![/]'} {label:<18} {detail}")
        if not ok and fix_hint:
            problems.append(fix_hint)

    report(
        sys.version_info[:2] >= MINIMUM_PYTHON,
        "python",
        str(data["python"]),
        f"upgrade to Python {'.'.join(map(str, MINIMUM_PYTHON))} or newer",
    )

    backends = data["optional_backends"]
    missing = [name for name, ok in backends.items() if not ok]
    report(
        not missing,
        "analyzers",
        ", ".join(n for n, ok in backends.items() if ok) or "none",
        f"pip install 'vibewithai[analysis]'  (missing: {', '.join(missing)})",
    )

    configured = CredentialStore().providers()
    report(
        bool(configured),
        "credentials",
        ", ".join(configured) if configured else "none configured",
        "run `vibewithai init`, or set VIBEWITHAI_<PROVIDER>_API_KEY",
    )

    project_config = find_project_config()
    report(True, "project config", str(project_config) if project_config else "using defaults")

    cache_path = cache_dir()
    try:
        cache_path.mkdir(parents=True, exist_ok=True)
        writable = os.access(cache_path, os.W_OK)
    except OSError:
        writable = False
    report(
        writable,
        "cache",
        str(cache_path),
        f"make {cache_path} writable, or set VIBEWITHAI_CACHE_DIR",
    )

    creds = credentials_file()
    if creds.exists():
        mode = stat_module.S_IMODE(creds.stat().st_mode)
        report(mode == _OWNER_ONLY, "credential perms", oct(mode), f"chmod 600 {creds}")

    if problems:
        out.print("\n[bold]To fix[/]")
        for item in problems:
            out.print(f"  [cyan]→[/] {item}")
    else:
        out.print("\n[green]Everything looks good.[/]")


@app.command()
def providers() -> None:
    """List every supported AI provider and whether a credential is available."""
    from vibewithai.config import CredentialStore
    from vibewithai.providers import specs_by_priority

    store = CredentialStore()
    table = Table(title="supported providers", title_style="bold")
    table.add_column("provider", style="cyan")
    table.add_column("name")
    table.add_column("default model", style="dim")
    table.add_column("status")

    for spec in specs_by_priority():
        if spec.requires:
            status = f"[dim]needs `pip install {spec.requires}`[/]"
        elif spec.local:
            status = "[dim]local, no key needed[/]"
        else:
            secret = store.get(spec.name)
            status = (
                f"[green]configured[/] [dim]{secret.hint}[/]" if secret is not None else "[dim]—[/]"
            )
        table.add_row(spec.name, spec.label, spec.default_model, status)
    out.print(table)


@app.command()
def examples() -> None:
    """Show usage examples tailored to the detected project."""
    from vibewithai.scanner import scan_project

    try:
        framework = scan_project().primary_framework
    except VibeError:
        framework = None

    out.print(Panel("[bold]Usage examples[/]", border_style="cyan"))
    out.print("\n[bold]Command line[/]")
    for command, description in (
        ("vibewithai check", "full quality check; exits non-zero on high findings"),
        ("vibewithai review src/app.py", "review one file like a pull request"),
        ("vibewithai security --fail-on medium", "vulnerability audit for CI"),
        ("vibewithai fix src/app.py --yes", "apply fixes, backing up originals"),
        ("vibewithai check --format json", "machine-readable output"),
        ("vibewithai check --format html > report.html", "shareable report"),
    ):
        out.print(f"  [bold]{command}[/]\n      [dim]{description}[/]")

    out.print("\n[bold]Python[/]")
    out.print(
        "[dim]  import vibewithai\n\n"
        '  vibewithai.login("sk-proj-...", "AIza...")   # any keys, any order\n\n'
        "  result = vibewithai.check()\n"
        "  print(result.score, result.summary)\n\n"
        "  for finding in result.findings_at_or_above(vibewithai.Severity.HIGH):\n"
        "      print(finding.location, finding.title)[/]"
    )

    if framework:
        hints = {
            "FastAPI": (
                "vibewithai.security()",
                'vibewithai.ask("Are my endpoints validating input correctly?")',
            ),
            "Django": (
                "vibewithai.security()",
                'vibewithai.ask("Are there N+1 queries in my views?")',
            ),
            "Flask": ("vibewithai.security()", 'vibewithai.review("app.py")'),
            "Data Science": ("vibewithai.optimize()", "vibewithai.test()"),
        }
        out.print(f"\n[bold]For your {framework} project[/]")
        for line in hints.get(framework, ("vibewithai.check()", "vibewithai.review()")):
            out.print(f"  [dim]{line}[/]")

    out.print("\n[dim]Docs: https://github.com/vibewithai/vibewithai/tree/main/docs[/]")


@app.command()
def tutorial() -> None:
    """Walk through the core commands and what each is for."""
    from vibewithai.prompts import TASKS

    out.print(Panel("[bold]vibewithai in five minutes[/]", border_style="cyan"))
    out.print(
        "\nYou describe an [bold]engineering task[/]. The SDK handles provider\n"
        "selection, context building, token budgeting, retries and fallback.\n"
    )

    groups = {
        "Understand": ("check", "review", "explain", "ask"),
        "Improve": ("fix", "refactor", "optimize", "comment"),
        "Secure": ("security", "deploy"),
        "Create": ("test", "document", "readme", "generate"),
        "Ship": ("commit", "changelog"),
    }
    for group, names in groups.items():
        out.print(f"[bold]{group}[/]")
        for name in names:
            spec = TASKS.get(name)
            if spec is not None:
                out.print(f"  [cyan]{name:<10}[/] {spec.summary}")
        out.print()

    out.print("[bold]Every command returns structured data[/]")
    out.print(
        "[dim]  result.score       0–100 quality score\n"
        "  result.findings    Finding objects with severity and location\n"
        "  result.metrics     files, lines, complexity, cache hit rate\n"
        "  result.to_dict()   JSON-serialisable, safe to log[/]"
    )
    out.print("\n[bold]Safety[/]")
    out.print(
        "[dim]  • Nothing is written without --yes; originals are backed up\n"
        "  • Generated code is returned as data and never executed\n"
        "  • Writes cannot escape the project root\n"
        "  • Credentials never appear in logs or output[/]"
    )
    out.print("\nStart with [bold]vibewithai check[/].")


# --------------------------------------------------------------------------- #
# Configuration and cache
# --------------------------------------------------------------------------- #


@app.command()
def info(
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON instead of a table.")] = False,
) -> None:
    """Show version, interpreter and available analysis backends.

    Excludes environment variables and home-directory paths, so the output is
    safe to paste into a public bug report.
    """
    from vibewithai.core import runtime_info

    data = runtime_info()
    if as_json:
        out.print_json(json.dumps(data))
        return

    table = Table(title="vibewithai environment", show_header=False, title_style="bold")
    table.add_column("key", style="cyan")
    table.add_column("value")
    for key, value in data.items():
        if isinstance(value, dict):
            rendered = ", ".join(
                f"[green]{name}[/green]" if present else f"[dim]{name}[/dim]"
                for name, present in value.items()
            )
            table.add_row(key, rendered)
        else:
            table.add_row(key, str(value))
    out.print(table)


@config_app.command("show")
def config_show(
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON instead of a table.")] = False,
    project_root: ProjectOpt = None,
) -> None:
    """Print the fully resolved configuration.

    Credentials are never part of the configuration object, so this output
    contains no secrets by construction.
    """
    from vibewithai.config import load_config

    try:
        config = load_config(project_root=project_root)
    except VibeError as exc:
        _fail(exc)

    payload = config.to_dict()
    if as_json:
        out.print_json(json.dumps(payload, default=str))
        return

    table = Table(title="resolved configuration", show_header=True, title_style="bold")
    table.add_column("setting", style="cyan")
    table.add_column("value")
    for key, value in payload.items():
        rendered = json.dumps(value, default=str) if isinstance(value, (dict, list)) else str(value)
        table.add_row(key, rendered)
    out.print(table)

    if config.source_files:
        out.print("\n[dim]sources (least significant first):[/dim]")
        for path in config.source_files:
            # soft_wrap keeps the path on one line: a path broken across lines
            # cannot be copied, clicked, or piped into another command.
            out.print(f"  [dim]•[/dim] {path}", soft_wrap=True)
    else:
        out.print("\n[dim]no configuration files found; using built-in defaults[/dim]")


@config_app.command("path")
def config_path() -> None:
    """Print the configuration, credential and cache locations in use."""
    from vibewithai.config import cache_dir, credentials_file, find_project_config, user_config_file

    # soft_wrap throughout: these are paths users copy into other commands.
    out.print(f"[cyan]user config[/cyan]    {user_config_file()}", soft_wrap=True)
    out.print(f"[cyan]credentials[/cyan]    {credentials_file()}", soft_wrap=True)
    out.print(f"[cyan]cache[/cyan]          {cache_dir()}", soft_wrap=True)
    project = find_project_config()
    out.print(
        f"[cyan]project config[/cyan] {project if project else '[dim]none found[/dim]'}",
        soft_wrap=True,
    )


@config_app.command("providers")
def config_providers() -> None:
    """List providers that currently have a credential available."""
    from vibewithai.config import CredentialStore

    store = CredentialStore()
    names = store.providers()
    if not names:
        out.print("[yellow]no credentials configured[/yellow]")
        out.print("[dim]run `vibewithai init` or set VIBEWITHAI_<PROVIDER>_API_KEY[/dim]")
        return

    table = Table(title="configured credentials", title_style="bold")
    table.add_column("provider", style="cyan")
    table.add_column("key")
    for name in names:
        secret = store.get(name)
        table.add_row(name, secret.hint if secret else "[dim]unavailable[/dim]")
    out.print(table)


@cache_app.command("stats")
def cache_stats() -> None:
    """Show cache entry count and total size on disk."""
    from vibewithai.config import cache_dir
    from vibewithai.core.cache import DiskCache

    stats = DiskCache(cache_dir()).stats()
    out.print(f"[cyan]directory[/cyan] {stats['directory']}")
    out.print(f"[cyan]entries[/cyan]   {stats['entries']}")
    out.print(f"[cyan]size[/cyan]      {stats['bytes'] / 1024:.1f} KiB")


@cache_app.command("clear")
def cache_clear(
    namespace: Annotated[
        str | None, typer.Option("--namespace", help="Clear only one namespace.")
    ] = None,
    expired_only: Annotated[
        bool, typer.Option("--expired-only", help="Remove only entries past their TTL.")
    ] = False,
) -> None:
    """Delete cached entries."""
    from vibewithai.config import cache_dir
    from vibewithai.core.cache import DiskCache

    cache = DiskCache(cache_dir())
    removed = cache.purge_expired() if expired_only else cache.clear(namespace=namespace)
    out.print(f"[green]removed[/green] {removed} entr{'y' if removed == 1 else 'ies'}")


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

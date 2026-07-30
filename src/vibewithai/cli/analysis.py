"""Commands that inspect code and return findings.

`check` is deliberately the only one that never needs a provider: it is the
most-used entry point, and a per-run cost there would make the tool something
people run occasionally rather than continuously.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from vibewithai.cli._shared import (
    ChangedOnlyOpt,
    DetailsOpt,
    FailOnOpt,
    FormatOpt,
    OfflineOpt,
    ProjectOpt,
    ProviderOpt,
    TargetArg,
    _changed_paths,
    _emit,
    _scope,
    app,
    err,
)

if TYPE_CHECKING:
    pass

__all__ = [
    "check",
    "coverage",
    "debug",
    "deploy",
    "explain",
    "optimize",
    "review",
    "security",
]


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

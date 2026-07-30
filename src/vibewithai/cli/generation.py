"""Commands that produce content — fixes, files, messages, answers.

None of them writes anything without `--yes`. The blast radius of a wrong
suggestion should be a diff you did not apply, not a file you have to recover.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from vibewithai.cli._shared import (
    ApplyOpt,
    FormatOpt,
    ProjectOpt,
    ProviderOpt,
    TargetArg,
    _emit,
    _emit_stream,
    _scope,
    app,
)

if TYPE_CHECKING:
    pass

__all__ = [
    "ask",
    "changelog_cmd",
    "comment",
    "commit_cmd",
    "document",
    "fix",
    "generate",
    "readme",
    "refactor",
    "test",
]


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

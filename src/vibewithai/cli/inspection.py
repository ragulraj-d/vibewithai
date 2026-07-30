"""Reading back what the tool resolved: configuration and cache state.

Every setting here comes from a five-layer merge. When a run behaves unexpectedly
the first question is almost always "which value actually won", and this is where
that is answered.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Annotated

import typer
from rich.table import Table

from vibewithai.cli._shared import (
    ProjectOpt,
    _fail,
    app,
    cache_app,
    config_app,
    out,
)
from vibewithai.exceptions import VibeError

if TYPE_CHECKING:
    pass

__all__ = [
    "cache_clear",
    "cache_stats",
    "config_path",
    "config_providers",
    "config_show",
    "info",
]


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

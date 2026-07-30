"""Getting set up, and finding out why something is not working.

These are the commands someone runs before they trust the tool, and the ones
they run when it disappoints them. Both cases reward being explicit about what
was found rather than what was expected.
"""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING, Annotated

import typer
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from vibewithai.cli._shared import (
    FormatOpt,
    ProviderOpt,
    app,
    err,
    out,
)
from vibewithai.exceptions import VibeError

if TYPE_CHECKING:
    pass

__all__ = [
    "doctor",
    "examples",
    "init",
    "login",
    "logout",
    "providers",
    "tutorial",
]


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
        + (", ".join(backends) if backends else "none — pip install --force-reinstall vibewithai")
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
def doctor(fmt: FormatOpt = "terminal") -> None:
    """Diagnose the installation and report anything that needs attention.

    Exits non-zero when something is actually broken, so `vibewithai doctor`
    works as a container health check. A missing optional analyzer is reported
    but does not fail: the SDK still works without it.
    """
    from vibewithai.diagnostics import doctor as diagnose

    report = diagnose()

    if fmt not in {"terminal", "text", ""}:
        sys.stdout.write(json.dumps(report.to_dict(), indent=2) + "\n")
        sys.stdout.flush()
        raise typer.Exit(code=0 if report.usable else 2)

    out.print("[bold]vibewithai doctor[/]\n")
    for check in report.checks:
        mark = (
            "[green]✓[/]"
            if check.ok
            else ("[red]✗[/]" if check.severity == "error" else "[yellow]![/]")
        )
        out.print(f"  {mark} {check.name:<18} {escape(check.detail)}")

    problems = [c for c in report.failures if c.remediation]
    if problems:
        out.print("\n[bold]To fix[/]")
        for check in problems:
            out.print(f"  [cyan]→[/] {escape(check.remediation)}")
    else:
        out.print("\n[green]Everything looks good.[/]")

    raise typer.Exit(code=0 if report.usable else 2)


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

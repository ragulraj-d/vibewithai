"""The one place third-party code extends the SDK.

A package advertises a callable in the ``vibewithai.plugins`` entry-point group.
That callable receives :func:`register` and may add any combination of five
things:

* **Providers** — a new AI backend. An OpenAI-compatible one needs only a spec.
* **Analyzers** — a new static check, run alongside the built-in ones.
* **Report formats** — a new renderer for :func:`~vibewithai.reports.render`.
* **Event sinks** — telemetry, audit logging, custom progress display.
* **Tasks** — a whole new command, declared as data and executed by the same
  engine as every built-in one.

Nothing may *replace* a built-in. A plugin that silently redefined ``check``
would change what a documented command does, invisibly to anyone reading the
project's configuration, so name collisions are refused rather than resolved.

Discovery happens on the first analysis of a process rather than at import, so
``import vibewithai`` stays fast and side-effect free while an installed plugin
still takes effect without anyone calling anything.

Example:
    >>> # In your package, exposed as a `vibewithai.plugins` entry point:
    >>> def setup(register):                                  # doctest: +SKIP
    ...     register(analyzer=MyAnalyzer())                   # doctest: +SKIP
    ...     register(report_format="teamcity", renderer=to_teamcity)  # doctest: +SKIP
"""

from __future__ import annotations

from importlib.metadata import entry_points
from typing import TYPE_CHECKING, Any

from vibewithai.analysis import register_analyzer
from vibewithai.core.logging import get_logger
from vibewithai.exceptions import ValidationError
from vibewithai.providers import register_provider
from vibewithai.reports import FORMATS

if TYPE_CHECKING:
    from collections.abc import Callable

    from vibewithai.analysis import Analyzer
    from vibewithai.events import EventSink
    from vibewithai.models import CommandResult
    from vibewithai.prompts import TaskSpec
    from vibewithai.providers import ProviderSpec
    from vibewithai.providers.registry import ProviderFactory

__all__ = ["discover_plugins", "register"]

_log = get_logger(__name__)
_PLUGIN_GROUP = "vibewithai.plugins"


def register(
    *,
    provider: ProviderSpec | None = None,
    provider_factory: ProviderFactory | None = None,
    analyzer: Analyzer | None = None,
    report_format: str | None = None,
    renderer: Callable[[CommandResult], str] | None = None,
    event_sink: EventSink | None = None,
    task: TaskSpec | None = None,
) -> None:
    """Register one extension of any supported kind.

    Args:
        provider: Provider specification to add to the provider registry.
        provider_factory: Optional non-OpenAI-compatible provider factory.
        analyzer: Analyzer implementation to add to static analysis.
        report_format: Name of the report format to add.
        renderer: Function used to render ``report_format``.
        event_sink: Receives every event the engine emits — the extension point
            for telemetry, audit logging and custom progress display. The bus
            redacts before dispatch, so a sink never sees a credential.
        task: A new command, declared the same way built-in ones are. It becomes
            available through :func:`~vibewithai.commands.engine.execute_task`
            and runs on the same pipeline, with no engine changes.

    Raises:
        ValidationError: If mutually dependent arguments are incomplete, or an
            extension would replace a built-in.
    """
    if provider is not None:
        register_provider(provider, provider_factory)
    elif provider_factory is not None:
        raise ValidationError(
            "provider_factory",
            "provider_factory requires provider.",
        )

    if analyzer is not None:
        register_analyzer(analyzer)

    if event_sink is not None:
        from vibewithai.events import subscribe

        subscribe(event_sink)

    if task is not None:
        _register_task(task)

    if (report_format is None) != (renderer is None):
        raise ValidationError(
            "report_format",
            "report_format and renderer must be supplied together.",
        )
    if report_format is not None and renderer is not None:
        name = report_format.strip().lower()
        if not name:
            raise ValidationError(
                "report_format", "report_format cannot be empty.", value=report_format
            )
        if name in FORMATS:
            raise ValidationError(
                "report_format",
                f"Report format {name!r} is already registered.",
                value=report_format,
            )
        FORMATS[name] = renderer


def _register_task(task: TaskSpec) -> None:
    """Add a task to the registry, refusing to shadow a built-in one.

    A plugin that silently replaced `check` would change what a documented
    command does, in a way nobody reading the project's config could see. Names
    are first-come and built-ins come first.

    Args:
        task: The task to add.

    Raises:
        ValidationError: If the name is empty or already taken.
    """
    from vibewithai.prompts import TASKS

    name = task.name.strip().lower()
    if not name:
        raise ValidationError("task", "task name cannot be empty.", value=task.name)
    if name in TASKS:
        raise ValidationError(
            "task",
            f"Task {name!r} already exists and will not be replaced.",
            value=task.name,
        )
    TASKS[name] = task
    _log.debug("task registered", extra={"task": name})


def discover_plugins() -> list[str]:
    """Load plugins advertised through the ``vibewithai.plugins`` entry-point group.

    A broken optional plugin is logged and skipped, so it cannot make core local
    analysis unavailable. The return value contains only plugins loaded
    successfully and is suitable for diagnostics.

    Returns:
        Names of successfully loaded plugin entry points.
    """
    discovered: list[str] = []
    entries: Any = entry_points()
    selected = (
        entries.select(group=_PLUGIN_GROUP)
        if hasattr(entries, "select")
        else entries.get(_PLUGIN_GROUP, [])
    )
    for entry in selected:
        try:
            initializer = entry.load()
            initializer(register)
        except Exception as exc:  # pragma: no cover - depends on installed third-party package
            _log.warning("plugin failed to load", extra={"plugin": entry.name, "error": str(exc)})
            continue
        discovered.append(entry.name)
    return discovered

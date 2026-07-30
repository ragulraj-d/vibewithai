"""Unified extension registry for providers, analyzers, and report renderers.

Third-party packages expose a callable in the ``vibewithai.plugins`` entry-point
group. The callable receives :func:`register` and may register any combination
of supported extension types. Discovery is explicit so importing the package
remains fast and side-effect free.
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
    from vibewithai.models import CommandResult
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
) -> None:
    """Register one provider, analyzer, or report renderer.

    Args:
        provider: Provider specification to add to the provider registry.
        provider_factory: Optional non-OpenAI-compatible provider factory.
        analyzer: Analyzer implementation to add to static analysis.
        report_format: Name of the report format to add.
        renderer: Function used to render ``report_format``.

    Raises:
        ValidationError: If mutually dependent arguments are incomplete, or a
            renderer would replace a built-in format.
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

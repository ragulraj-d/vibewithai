"""Tests for the public plugin facade."""

from __future__ import annotations

from typing import Any

import pytest

from vibewithai.exceptions import ValidationError
from vibewithai.plugins import discover_plugins, register
from vibewithai.reports import FORMATS


class _Entry:
    """Minimal entry-point stand-in used without installing a package."""

    def __init__(self, name: str, initializer: Any) -> None:
        self.name = name
        self._initializer = initializer

    def load(self) -> Any:
        """Return the configured plugin initializer."""
        return self._initializer


class _Entries:
    """Entry-point collection supporting the modern metadata API."""

    def __init__(self, entries: list[_Entry]) -> None:
        self.entries = entries

    def select(self, *, group: str) -> list[_Entry]:
        """Return entries for the requested group."""
        assert group == "vibewithai.plugins"
        return self.entries


def test_register_requires_a_report_name_and_renderer_together() -> None:
    """A partial renderer registration would leave a broken registry entry."""
    with pytest.raises(ValidationError, match="supplied together"):
        register(report_format="plain")


def test_register_adds_a_custom_report_renderer() -> None:
    """Report plugins share the same renderer registry as built-in formats."""
    name = "plugin-test-format"
    register(report_format=name, renderer=lambda result: result.command)
    assert FORMATS[name].__name__ == "<lambda>"


def test_discovery_loads_working_plugins_and_skips_broken_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One optional plugin must not stop the rest from loading."""
    loaded: list[str] = []

    def working(registry: Any) -> None:
        del registry
        loaded.append("working")

    def broken(registry: Any) -> None:
        del registry
        raise RuntimeError("broken plugin")

    monkeypatch.setattr(
        "vibewithai.plugins.entry_points",
        lambda: _Entries([_Entry("working", working), _Entry("broken", broken)]),
    )

    assert discover_plugins() == ["working"]
    assert loaded == ["working"]

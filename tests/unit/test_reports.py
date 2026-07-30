"""Tests for result renderers."""

from __future__ import annotations

import json

import pytest

from vibewithai.exceptions import ValidationError
from vibewithai.models import CommandResult, Finding, Severity, SourceLocation
from vibewithai.reports import render, render_html, render_json, render_markdown


@pytest.fixture
def result() -> CommandResult:
    """Return a result containing punctuation and HTML-sensitive content."""
    return CommandResult(
        command="check",
        summary="Found an issue",
        findings=[
            Finding(
                title="Unsafe <tag> | value",
                severity=Severity.HIGH,
                location=SourceLocation(path="app.py", line=2),
            )
        ],
    )


def test_json_renderer_is_parseable(result: CommandResult) -> None:
    """JSON reports are intended for CI consumers."""
    assert json.loads(render_json(result))["command"] == "check"


def test_markdown_escapes_table_delimiters(result: CommandResult) -> None:
    """A finding title cannot create an accidental extra Markdown column."""
    assert "Unsafe <tag> \\| value" in render_markdown(result)


def test_html_escapes_user_content(result: CommandResult) -> None:
    """Findings can originate in source text and must not become markup."""
    report = render_html(result)
    assert "Unsafe &lt;tag&gt; | value" in report
    assert "Unsafe <tag>" not in report


@pytest.mark.parametrize("fmt", ["json", "markdown", "html"])
def test_dispatches_each_renderer(result: CommandResult, fmt: str) -> None:
    """The public dispatcher exposes all shipped non-terminal formats."""
    assert render(result, fmt)


def test_rejects_an_unknown_format(result: CommandResult) -> None:
    """Typos should not silently yield a misleading report."""
    with pytest.raises(ValidationError, match="unknown format"):
        render(result, "pdf")

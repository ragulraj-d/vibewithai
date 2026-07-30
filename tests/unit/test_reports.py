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


class TestRichMarkupIsNotEatenByTheRenderer:
    """Square brackets are ordinary in data and are style syntax to rich.

    `pip install 'vibewithai[analysis]'` rendered as `pip install 'vibewithai'`
    — advice that runs and does nothing. Everything a renderer interpolates
    comes from outside this module, so all of it is escaped.
    """

    def _rendered(self, result) -> str:
        import io

        from rich.console import Console

        from vibewithai.reports import render_terminal

        buffer = io.StringIO()
        render_terminal(result, Console(file=buffer, width=200, soft_wrap=True), verbose=True)
        return buffer.getvalue()

    def test_a_bracketed_finding_title_survives(self):
        from vibewithai.models import CommandResult, Finding, Severity

        result = CommandResult(command="check")
        result.add_finding(Finding(title="Install vibewithai[analysis]", severity=Severity.HIGH))
        assert "vibewithai[analysis]" in self._rendered(result)

    def test_a_bracketed_warning_survives(self):
        from vibewithai.models import CommandResult

        result = CommandResult(command="check")
        result.add_warning("Install them with: pip install 'vibewithai[analysis]'")
        assert "vibewithai[analysis]" in self._rendered(result)

    def test_a_bracketed_summary_survives(self):
        from vibewithai.models import CommandResult

        result = CommandResult(command="check", summary="Run pip install 'vibewithai[analysis]'")
        assert "vibewithai[analysis]" in self._rendered(result)

    def test_a_bracketed_remediation_survives(self):
        from vibewithai.models import CommandResult, Status

        result = CommandResult(command="check", status=Status.ERROR)
        result.error = {
            "code": "missing",
            "message": "Backends are missing.",
            "remediation": "pip install 'vibewithai[analysis]'",
        }
        assert "vibewithai[analysis]" in self._rendered(result)

    def test_the_doctor_remediation_survives(self):
        from typer.testing import CliRunner

        from vibewithai.cli import app

        output = CliRunner().invoke(app, ["doctor"]).output
        # Only meaningful when a backend is actually missing; when all are
        # installed there is nothing to render, and nothing to get wrong.
        if "missing:" in output:
            assert "vibewithai[analysis]" in output

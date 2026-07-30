"""Golden tests: the shapes users build against must not change silently.

A result's JSON keys, a report's structure and an exit code are contracts. They
are not documented as such anywhere a type checker can see, so the only thing
standing between a rename and someone's broken CI pipeline is a test that says
"this field is called this".

Golden files are checked in under ``tests/golden/``. When one of these fails,
the question is not "how do I update the file" but "is this a breaking change,
and does it belong in a major release". Run with ``UPDATE_GOLDEN=1``
only once that question has an answer.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from vibewithai.models import (
    CommandResult,
    Finding,
    Severity,
    SourceLocation,
    Status,
    Suggestion,
    TokenUsage,
)
from vibewithai.reports import render

GOLDEN = Path(__file__).parent.parent / "golden"

#: Values that legitimately differ between runs. Replaced before comparison so a
#: golden file pins the shape without pinning the clock.
_VOLATILE = (
    (re.compile(r'"created_at": "[^"]*"'), '"created_at": "<timestamp>"'),
    (re.compile(r'"version": "\d+\.\d+\.\d+[^"]*"'), '"version": "<version>"'),
    (re.compile(r'time="[\d.]+"'), 'time="0.000"'),
    (re.compile(r'"execution_time": [\d.]+'), '"execution_time": 0.0'),
    (re.compile(r'"duration": [\d.]+'), '"duration": 0.0'),
    (re.compile(r"\d{4}-\d{2}-\d{2}T[\d:.]+"), "<timestamp>"),
)


def _stable(text: str) -> str:
    """Replace values that change between runs but are not part of the shape."""
    for pattern, replacement in _VOLATILE:
        text = pattern.sub(replacement, text)
    return text


def _compare(name: str, actual: str) -> None:
    """Compare ``actual`` against the golden file, or write it when asked."""
    path = GOLDEN / name
    actual = _stable(actual)

    # Deliberately not a VIBEWITHAI_* name: the conftest scrubs that namespace
    # so a developer's real settings cannot influence a test run.
    if os.environ.get("UPDATE_GOLDEN"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8")
        return

    if not path.exists():
        pytest.fail(
            f"missing golden file {path}. " f"Create it with UPDATE_GOLDEN=1 pytest {__file__}"
        )
    expected = path.read_text(encoding="utf-8")
    assert actual == expected, (
        f"{name} changed.\n\n"
        f"This is a change to output somebody may be parsing. If it is "
        f"intentional, decide whether it is breaking, then regenerate with "
        f"UPDATE_GOLDEN=1."
    )


@pytest.fixture
def result() -> CommandResult:
    """A result exercising every field a renderer can encounter."""
    out = CommandResult(command="check", summary="3 issues found across 2 files.")
    out.add_finding(
        Finding(
            title="Unused import",
            detail="`os` is imported but never used.",
            severity=Severity.LOW,
            location=SourceLocation(path="src/app.py", line=3),
            rule_id="F401",
            source="ruff",
        )
    )
    out.add_finding(
        Finding(
            title="Hardcoded credential",
            detail="An API key appears to be committed in source.",
            severity=Severity.CRITICAL,
            location=SourceLocation(path="src/auth.py", line=41, end_line=43, symbol="login"),
            rule_id="B105",
            source="bandit",
            fix="token = os.environ['API_TOKEN']",
        )
    )
    out.add_finding(
        Finding(
            title="Error is swallowed",
            detail="The bare `except` hides failures from the caller.",
            severity=Severity.MEDIUM,
            location=SourceLocation(path="src/auth.py", line=88),
            source="ai:openai",
            confidence=0.72,
            tags=("ai",),
        )
    )
    out.add_suggestion(
        Suggestion(
            title="Extract token parsing",
            rationale="It is duplicated in three call sites.",
            effort="medium",
        )
    )
    out.add_warning("Some related files were omitted to stay within the context budget.")
    out.metrics.update({"files": 2.0, "lines": 240.0, "findings": 3.0})
    out.usage = TokenUsage(prompt_tokens=1200, completion_tokens=300)
    out.provider = "openai"
    out.model = "gpt-4o-mini"
    out.execution_time = 1.234
    out.derive_status(blocking=Severity.HIGH)
    out.derive_score()
    return out


class TestGoldenReports:
    @pytest.mark.parametrize("fmt", ["json", "markdown", "sarif", "junit", "github"])
    def test_the_rendered_shape_is_unchanged(self, fmt, result):
        _compare(f"report.{fmt}", render(result, fmt))

    def test_an_empty_result_renders_predictably(self):
        # The passing case is the one CI sees most, and the one most likely to
        # be special-cased into something inconsistent.
        clean = CommandResult(command="check", summary="No issues found.")
        clean.derive_status(blocking=Severity.HIGH)
        clean.derive_score()
        _compare("clean.json", render(clean, "json"))
        _compare("clean.junit", render(clean, "junit"))

    def test_an_errored_result_renders_predictably(self):
        failed = CommandResult(command="check", status=Status.ERROR)
        failed.summary = "No AI provider is connected."
        failed.error = {
            "code": "missing_credentials",
            "message": "No AI provider is connected.",
            "remediation": "Run `vibewithai init`.",
            "context": {},
        }
        _compare("error.json", render(failed, "json"))


class TestResultContract:
    """The keys a caller reads. Renaming one breaks scripts silently."""

    def test_the_top_level_keys_are_stable(self, result):
        payload = json.loads(render(result, "json"))
        assert set(payload) == {
            "artifacts",
            "cache_hit",
            "command",
            "confidence",
            "counts_by_severity",
            "created_at",
            "duration",
            "error",
            "estimated_cost",
            "execution_time",
            "files",
            "findings",
            "metadata",
            "metrics",
            "model",
            "provider",
            "score",
            "source",
            "status",
            "suggestions",
            "summary",
            "usage",
            "warnings",
        }

    def test_a_findings_keys_are_stable(self, result):
        payload = json.loads(render(result, "json"))
        assert set(payload["findings"][0]) == {
            "title",
            "detail",
            "severity",
            "location",
            "rule_id",
            "source",
            "confidence",
            "fix",
            "tags",
        }

    def test_the_location_keys_are_stable(self, result):
        # Absent fields are omitted rather than serialised as null, so the
        # assertion is on the vocabulary, not on every key being present.
        payload = json.loads(render(result, "json"))
        known = {"path", "line", "end_line", "column", "symbol"}
        for finding in payload["findings"]:
            if finding.get("location"):
                assert set(finding["location"]) <= known
                assert "path" in finding["location"]

    @pytest.mark.parametrize(
        ("status", "code"),
        [
            (Status.SUCCESS, 0),
            (Status.WARNING, 0),
            (Status.SKIPPED, 0),
            (Status.FAILED, 1),
            (Status.ERROR, 2),
        ],
    )
    def test_exit_codes_are_stable(self, status, code):
        # Documented in the CLI's module docstring and relied on by every
        # pipeline that gates on this tool.
        assert CommandResult(command="check", status=status).exit_code == code

    def test_severity_values_are_stable(self):
        # These strings appear in config files users have already written.
        assert [s.value for s in Severity] == ["info", "low", "medium", "high", "critical"]

    def test_status_values_are_stable(self):
        assert {s.value for s in Status} == {
            "success",
            "warning",
            "failed",
            "error",
            "skipped",
        }


class TestDocumentationIsHonest:
    """Docs promise an interface. A promise nothing checks goes stale silently."""

    def test_every_local_link_resolves(self):
        import re
        from pathlib import Path

        root = Path(__file__).parent.parent.parent
        broken = []
        for markdown in [*root.glob("*.md"), *(root / "docs").rglob("*.md")]:
            text = markdown.read_text(encoding="utf-8")
            for match in re.finditer(r"\[([^\]]+)\]\(([^)#]+?)(?:#[^)]*)?\)", text):
                target = match.group(2)
                if target.startswith(("http://", "https://", "mailto:")):
                    continue
                if not (markdown.parent / target).resolve().exists():
                    broken.append(f"{markdown.name}: {target}")
        assert not broken, broken

    def test_the_readme_documents_the_real_plugin_signature(self):
        # This example was wrong once: it named a `reporter=` keyword that has
        # never existed, so anyone copying it got a TypeError.
        import inspect
        import re
        from pathlib import Path

        from vibewithai.plugins import register

        readme = (Path(__file__).parent.parent.parent / "README.md").read_text(encoding="utf-8")
        accepted = set(inspect.signature(register).parameters)
        used = set(re.findall(r"register\((\w+)=", readme))
        assert used <= accepted, f"README uses non-existent keywords: {used - accepted}"

    def test_every_documented_format_is_registered(self):
        import re
        from pathlib import Path

        from vibewithai.reports import FORMATS

        docs = Path(__file__).parent.parent.parent / "docs" / "api-reference.md"
        text = docs.read_text(encoding="utf-8")
        section = text.split("### `render(result, fmt)`")[1].split("##")[0]
        named = set(re.findall(r"^\| `([a-z-]+)`", section, re.M))
        assert named, "the format table could not be parsed"
        assert named <= set(FORMATS), f"documented but unregistered: {named - set(FORMATS)}"

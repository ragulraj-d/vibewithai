"""Tests for what the engine accepts from a model response.

Two failure modes matter here, and both destroy trust rather than raising:
a finding that points at a line the file does not have, and a response whose
items were quietly discarded so the report is shorter than the model's answer.
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx

import vibewithai
from vibewithai.auth import get_auth_manager, reset_auth_manager
from vibewithai.commands.engine import _report_rejects, _verify_location
from vibewithai.config import Config
from vibewithai.models import CommandResult, Finding, Severity, SourceLocation
from vibewithai.providers import close_all_clients

KEY = "sk-proj-validationtestkey1"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _clean():
    reset_auth_manager()
    yield
    reset_auth_manager()
    close_all_clients()


@pytest.fixture
def config(project) -> Config:
    return Config.default(project_root=project)


def _finding(path: str = "src/app.py", line: int | None = 10) -> Finding:
    return Finding(
        title="Something",
        detail="detail",
        severity=Severity.MEDIUM,
        location=SourceLocation(path=path, line=line),
    )


class TestLineVerification:
    def test_a_line_inside_the_file_survives(self):
        checked = _verify_location(_finding(line=10), {"src/app.py": 40})
        assert checked.location.line == 10

    def test_the_last_line_is_valid(self):
        checked = _verify_location(_finding(line=40), {"src/app.py": 40})
        assert checked.location.line == 40

    def test_an_impossible_line_is_dropped(self):
        # A finding pointing at line 4000 of a 40-line file sends the developer
        # somewhere that does not exist, and they stop trusting the rest.
        checked = _verify_location(_finding(line=4000), {"src/app.py": 40})
        assert checked.location.line is None

    def test_the_claim_itself_is_kept(self):
        # Only the unsupportable part goes; the text is usually still right.
        checked = _verify_location(_finding(line=4000), {"src/app.py": 40})
        assert checked.title == "Something"
        assert checked.location.path == "src/app.py"

    def test_a_dropped_line_is_recorded_in_the_tags(self):
        checked = _verify_location(_finding(line=4000), {"src/app.py": 40})
        assert "line-unverified" in checked.tags

    def test_an_unscanned_file_is_not_checked(self):
        # An unknown length is not a short one.
        checked = _verify_location(_finding(path="other.py", line=9999), {"src/app.py": 40})
        assert checked.location.line == 9999

    def test_a_finding_without_a_line_is_untouched(self):
        finding = _finding(line=None)
        assert _verify_location(finding, {"src/app.py": 40}) is finding

    def test_a_finding_without_a_location_is_untouched(self):
        finding = Finding(title="t", detail="d", severity=Severity.LOW)
        assert _verify_location(finding, {"src/app.py": 40}) is finding


class TestRejectReporting:
    def test_nothing_is_recorded_when_nothing_was_rejected(self):
        result = CommandResult(command="review")
        _report_rejects(result, 0, 5)
        assert "response_rejected" not in result.metadata
        assert result.warnings == []

    def test_the_count_is_recorded(self):
        result = CommandResult(command="review")
        _report_rejects(result, 2, 10)
        assert result.metadata["response_rejected"] == 2

    def test_a_few_rejects_do_not_warn(self):
        # Two bad items out of ten is noise, not a story.
        result = CommandResult(command="review")
        _report_rejects(result, 2, 10)
        assert result.warnings == []

    def test_losing_most_of_a_response_warns(self):
        result = CommandResult(command="review")
        _report_rejects(result, 6, 10)
        assert any("6 of 10" in w for w in result.warnings)

    def test_losing_all_of_it_says_so_plainly(self):
        result = CommandResult(command="review")
        _report_rejects(result, 4, 4)
        assert any("every item" in w for w in result.warnings)


class TestEndToEnd:
    @respx.mock
    def test_a_hallucinated_line_does_not_reach_the_result(self, config, project):
        respx.get("https://api.openai.com/v1/models").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        payload = {
            "summary": "One issue.",
            "findings": [
                {
                    "title": "Broken thing",
                    "detail": "why",
                    "severity": "high",
                    "path": "src/sample/core.py",
                    "line": 999_999,
                }
            ],
        }
        respx.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "model": "gpt-4o-mini",
                    "choices": [{"message": {"content": json.dumps(payload)}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )
        )
        get_auth_manager().login(KEY)

        result = vibewithai.review(target="src/sample/core.py", config=config)
        ai = [f for f in result.findings if f.source.startswith("ai:")]
        assert ai, "the finding itself must survive"
        assert ai[0].location.line is None

    @respx.mock
    def test_malformed_items_are_counted_not_hidden(self, config):
        respx.get("https://api.openai.com/v1/models").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        payload = {
            "summary": "Some issues.",
            "findings": [
                {"title": "Real one", "detail": "d", "severity": "low"},
                {"detail": "no title, unusable"},
                "not even an object",
            ],
        }
        respx.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "model": "gpt-4o-mini",
                    "choices": [{"message": {"content": json.dumps(payload)}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )
        )
        get_auth_manager().login(KEY)

        result = vibewithai.review(target="src/sample/core.py", config=config)
        assert result.metadata["response_rejected"] == 2
        assert any("2 of 3" in w for w in result.warnings)

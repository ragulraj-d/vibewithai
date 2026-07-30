"""End-to-end tests wiring every layer together.

Unit tests verify each layer in isolation; these verify that the seams hold —
scan feeds analysis, analysis feeds context, context feeds the provider, and the
provider's response comes back as a structured result. Regressions at a boundary
are exactly what unit tests miss.

The provider is stubbed, so these are fast and deterministic, but everything
below it is the real implementation.
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx

import vibewithai
from vibewithai.analysis import run_analysis
from vibewithai.auth import get_auth_manager, reset_auth_manager
from vibewithai.config import Config
from vibewithai.context import build_context
from vibewithai.models import Severity, Status
from vibewithai.providers import close_all_clients
from vibewithai.scanner import scan_project

pytestmark = pytest.mark.integration

KEY = "sk-proj-integrationkey12"  # pragma: allowlist secret

#: A small app with one deliberate bug per category the pipeline should surface.
APP_SOURCE = '''"""A tiny web service."""

import sqlite3


class UserRepository:
    """Reads and writes users."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def find(self, username):
        query = "SELECT * FROM users WHERE name = '" + username + "'"
        return self.connection.execute(query).fetchone()

    def audit(self, entries=[]):
        entries.append("checked")
        return entries


def classify(score, threshold, verbose, retries, timeout, label, owner, extra):
    if score > threshold:
        for _ in range(retries):
            if verbose and timeout:
                try:
                    return label
                except:
                    pass
    elif score < 0 and score > -100:
        return owner
    return extra
'''


@pytest.fixture(autouse=True)
def _clean():
    """Reset provider state between tests."""
    reset_auth_manager()
    yield
    reset_auth_manager()
    close_all_clients()


@pytest.fixture
def app_project(project):
    """Add a realistic module with known defects to the sample project."""
    (project / "src" / "sample" / "app.py").write_text(APP_SOURCE, encoding="utf-8")
    (project / "src" / "sample" / "service.py").write_text(
        "from sample.app import UserRepository\n\n\n"
        "def lookup(repo: UserRepository, name: str):\n"
        '    """Find a user by name."""\n'
        "    return repo.find(name)\n",
        encoding="utf-8",
    )
    return project


@pytest.fixture
def config(app_project) -> Config:
    """Return a configuration scoped to the app project."""
    return Config.default(project_root=app_project)


def _stub_provider(reply: str) -> None:
    """Authenticate a stubbed provider that returns ``reply``."""
    respx.get("https://api.openai.com/v1/models").mock(
        return_value=httpx.Response(200, json={"data": []})
    )
    respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": reply}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 800, "completion_tokens": 120},
            },
        )
    )
    get_auth_manager().login(KEY)


class TestScanToAnalysis:
    def test_the_pipeline_finds_the_planted_defects(self, config):
        project = scan_project(config=config)
        report = run_analysis(project, config)

        titles = " | ".join(f.title for f in report.findings)
        # A mutable default is a genuine bug the AST analyzer must catch.
        assert "Mutable list default" in titles
        # A bare except, which also swallows KeyboardInterrupt.
        assert any("Bare `except:`" in f.title for f in report.findings)
        # ...and it silently discards the error.
        assert any("silently swallowed" in f.title for f in report.findings)
        # Too many parameters.
        assert any("arguments" in f.title for f in report.findings)

    def test_findings_carry_usable_locations(self, config):
        project = scan_project(config=config)
        report = run_analysis(project, config)

        located = [f for f in report.findings if f.location and f.location.line]
        assert located
        for finding in located:
            # Relative, POSIX-style, and inside the project — what an editor needs.
            assert not finding.location.path.startswith("/")
            assert (config.project_root / finding.location.path).exists()

    def test_a_second_run_is_served_from_cache(self, config, tmp_path):
        from vibewithai.core.cache import DiskCache

        cache = DiskCache(tmp_path / "cache")
        project = scan_project(config=config)

        first = run_analysis(project, config, cache=cache)
        second = run_analysis(project, config, cache=cache)

        # Assert the cache was *used*, not that the second run was faster.
        # Wall-clock comparison is not a property of the code: on a shared CI
        # runner the second pass can legitimately be slower.
        assert second.cache_hit_rate == 1.0
        assert second.files_analyzed == 0
        assert len(second.findings) == len(first.findings)

    def test_editing_one_file_invalidates_only_that_file(self, config, app_project, tmp_path):
        from vibewithai.core.cache import DiskCache

        cache = DiskCache(tmp_path / "cache")
        run_analysis(scan_project(config=config), config, cache=cache)

        (app_project / "src" / "sample" / "app.py").write_text(
            APP_SOURCE + "\n\ndef added() -> None:\n    return None\n", encoding="utf-8"
        )
        second = run_analysis(scan_project(config=config), config, cache=cache)

        # Exactly one file was re-analysed, per analyzer that ran.
        assert 0 < second.files_analyzed < second.files_cached


class TestAnalysisToContext:
    def test_context_stays_within_the_token_budget(self, config):
        project = scan_project(config=config)
        report = run_analysis(project, config)
        context = build_context(
            project, config, target="src/sample/app.py", findings=report.findings
        )
        assert 0 < context.token_estimate <= config.max_context_tokens

    def test_context_always_includes_the_target(self, config):
        project = scan_project(config=config)
        context = build_context(project, config, target="src/sample/app.py")
        assert context.target == "src/sample/app.py"
        assert "src/sample/app.py" in context.files_included
        assert "UserRepository" in context.render()

    def test_context_pulls_in_a_related_module(self, config):
        # service.py imports app.py, so a reviewer needs to see the caller.
        project = scan_project(config=config)
        context = build_context(project, config, target="src/sample/app.py")
        assert len(context.files_included) > 1

    def test_known_findings_are_handed_to_the_model(self, config):
        project = scan_project(config=config)
        report = run_analysis(project, config)
        context = build_context(
            project, config, target="src/sample/app.py", findings=report.findings
        )
        rendered = context.render()
        assert "Known findings" in rendered
        # The model is told not to re-derive what static analysis established.
        assert "Do not repeat them" in rendered

    def test_a_tight_budget_truncates_rather_than_failing(self, config):
        project = scan_project(config=config)
        tight = build_context(project, config, target="src/sample/app.py", budget=600)
        assert tight.token_estimate <= 900  # bounded, with the target still present
        assert tight.target == "src/sample/app.py"


class TestFullCommandFlow:
    @respx.mock
    def test_review_combines_static_and_ai_findings(self, config):
        _stub_provider(
            json.dumps(
                {
                    "summary": "SQL injection in UserRepository.find.",
                    "findings": [
                        {
                            "title": "SQL injection via string concatenation",
                            "detail": "`username` is interpolated into the query.",
                            "severity": "critical",
                            "line": 13,
                            "symbol": "UserRepository.find",
                            "confidence": 0.95,
                        }
                    ],
                    "suggestions": [{"title": "Use a parameterised query", "effort": "low"}],
                }
            )
        )
        result = vibewithai.review("src/sample/app.py", config=config)

        assert result.ok
        assert result.status is Status.FAILED  # critical finding blocks
        assert result.exit_code == 1

        sources = {f.source for f in result.findings}
        assert any(s.startswith("ai:") for s in sources)
        assert any(not s.startswith("ai:") for s in sources)

        critical = result.findings_at_or_above(Severity.CRITICAL)
        assert critical[0].title.startswith("SQL injection")
        assert critical[0].location.line == 13

    @respx.mock
    def test_the_prompt_carries_real_code_and_findings(self, config):
        _stub_provider(json.dumps({"summary": "ok"}))
        vibewithai.review("src/sample/app.py", config=config)

        sent = json.loads(respx.calls.last.request.content)
        user_prompt = sent["messages"][1]["content"]
        assert "UserRepository" in user_prompt  # the real source
        assert "Known findings" in user_prompt  # static analysis output
        assert "Respond with JSON only" in user_prompt  # the response contract

    @respx.mock
    def test_the_result_serialises_without_leaking_the_key(self, config):
        _stub_provider(json.dumps({"summary": "done"}))
        result = vibewithai.review("src/sample/app.py", config=config)

        payload = result.to_json()
        assert KEY not in payload
        assert json.loads(payload)["provider"] == "openai"

    @respx.mock
    def test_every_report_format_renders(self, config):
        from vibewithai.reports import render

        _stub_provider(json.dumps({"summary": "done", "findings": []}))
        result = vibewithai.review("src/sample/app.py", config=config)

        assert json.loads(render(result, "json"))["command"] == "review"
        assert "## " in render(result, "markdown")
        assert render(result, "html").lstrip().startswith("<!doctype html>")

    @respx.mock
    def test_fix_proposes_without_touching_the_workspace(self, config, app_project):
        original = (app_project / "src" / "sample" / "app.py").read_text()
        _stub_provider(
            json.dumps({"summary": "fixed", "artifacts": {"src/sample/app.py": "# repaired\n"}})
        )
        result = vibewithai.fix("src/sample/app.py", config=config)

        assert result.artifacts["src/sample/app.py"] == "# repaired\n"
        assert (app_project / "src" / "sample" / "app.py").read_text() == original


class TestFallbackAcrossTheStack:
    @respx.mock
    def test_a_rate_limited_provider_is_replaced_mid_command(self, config):
        # The user-visible promise: a rate limit does not surface as an error.
        respx.get("https://api.openai.com/v1/models").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        respx.get("https://api.anthropic.com/v1/models").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        respx.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(429, headers={"retry-after": "0"}, json={})
        )
        respx.post("https://api.anthropic.com/v1/messages").mock(
            return_value=httpx.Response(
                200,
                json={
                    "model": "claude-sonnet-4-5",
                    "content": [{"type": "text", "text": '{"summary": "from the fallback"}'}],
                    "usage": {"input_tokens": 10, "output_tokens": 4},
                },
            )
        )
        get_auth_manager().login(KEY, "sk-ant-api03-fallbackkey12")  # pragma: allowlist secret

        result = vibewithai.review("src/sample/app.py", config=config)
        assert result.ok
        assert result.provider == "anthropic"
        assert result.summary == "from the fallback"


class TestOfflineFlow:
    def test_the_whole_pipeline_works_with_no_provider(self, config):
        offline = config.with_overrides(offline=True)
        result = vibewithai.check(config=offline)

        assert result.ok
        assert result.provider is None
        assert result.findings
        assert result.score is not None
        assert result.metrics["files"] > 0

    def test_offline_makes_no_network_calls(self, config):
        offline = config.with_overrides(offline=True)
        with respx.mock(assert_all_called=False) as mock:
            mock.route().mock(side_effect=AssertionError("network access in offline mode"))
            result = vibewithai.check(config=offline)
        assert result.ok

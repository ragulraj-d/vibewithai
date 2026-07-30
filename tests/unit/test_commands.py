"""Tests for the command engine and the public command API.

These cover the behaviour every command shares — the offline path, response
parsing, artifact safety and error containment — rather than re-testing each of
the nineteen wrappers, which differ only in which :class:`TaskSpec` they select.

No test here reaches a real provider. The engine is exercised either on its
offline path (no provider authenticated) or against a stubbed HTTP endpoint.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest
import respx

from vibewithai.auth import reset_auth_manager
from vibewithai.commands import api as commands
from vibewithai.commands.engine import execute_task
from vibewithai.commands.parsing import parse_response
from vibewithai.config import Config
from vibewithai.models import CommandResult, Severity, Status
from vibewithai.providers import close_all_clients

OPENAI_KEY = "sk-proj-commandtestkey12"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _clean():
    """Reset provider state between tests."""
    reset_auth_manager()
    yield
    reset_auth_manager()
    close_all_clients()


@pytest.fixture
def config(project: Path) -> Config:
    """Return a configuration scoped to the sample project."""
    return Config.default(project_root=project)


@pytest.fixture
def offline(project: Path) -> Config:
    """Return an offline configuration, so no command consults a provider."""
    return Config.default(project_root=project).with_overrides(offline=True)


def _connect(model_reply: str) -> None:
    """Authenticate a stubbed OpenAI provider that returns ``model_reply``."""
    from vibewithai.auth import get_auth_manager

    respx.get("https://api.openai.com/v1/models").mock(
        return_value=httpx.Response(200, json={"data": []})
    )
    respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": model_reply},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
        )
    )
    get_auth_manager().login(OPENAI_KEY)


class TestParseResponse:
    def test_parses_a_bare_json_object(self):
        assert parse_response('{"summary": "ok"}') == {"summary": "ok"}

    def test_parses_json_inside_a_code_fence(self):
        # Models wrap JSON in fences despite instructions; rejecting that would
        # turn a cosmetic deviation into a hard failure.
        assert parse_response('```json\n{"summary": "ok"}\n```') == {"summary": "ok"}

    def test_parses_json_after_a_preamble(self):
        parsed = parse_response('Sure, here is the result:\n{"summary": "ok"}')
        assert parsed == {"summary": "ok"}

    def test_returns_none_for_prose(self):
        assert parse_response("I could not analyse this file.") is None

    def test_returns_none_for_empty_input(self):
        assert parse_response("") is None
        assert parse_response("   ") is None

    def test_returns_none_for_a_json_array(self):
        # The contract is an object; a bare array means the model ignored it.
        assert parse_response("[1, 2, 3]") is None


class TestOfflinePath:
    def test_check_works_with_no_provider(self, offline):
        # The core promise: static analysis alone produces a real result.
        result = commands.check(config=offline)
        assert result.command == "check"
        assert result.score is not None
        assert result.metrics["files"] > 0

    def test_offline_result_explains_why_ai_was_skipped(self, offline):
        result = commands.review(config=offline)
        assert "offline mode" in result.summary
        assert result.metadata["ai_skipped"]

    def test_without_a_provider_the_reason_names_login(self, config):
        result = commands.review(config=config)
        assert "login" in result.summary

    def test_records_which_analyzers_ran(self, offline):
        assert "ast" in commands.check(config=offline).metadata["analyzers"]

    def test_finds_a_real_issue_in_the_sample_project(self, project, offline):
        (project / "src" / "sample" / "risky.py").write_text(
            "def f(items=[]):\n    items.append(1)\n    return items\n", encoding="utf-8"
        )
        result = commands.check(config=offline)
        assert any("Mutable list default" in f.title for f in result.findings)

    def test_a_blocking_finding_fails_the_gate(self, project, offline):
        (project / "src" / "sample" / "risky.py").write_text(
            "def f(items=[]):\n    return items\n", encoding="utf-8"
        )
        result = commands.check(config=offline)
        assert result.status is Status.FAILED
        assert result.exit_code == 1
        assert result.ok is True  # it ran correctly; it just found problems

    def test_a_clean_scope_passes(self, project, offline):
        result = commands.check("src/sample/__init__.py", config=offline)
        assert result.passed
        assert result.exit_code == 0

    def test_targeting_a_file_narrows_the_findings(self, project, offline):
        (project / "src" / "sample" / "risky.py").write_text(
            "def f(items=[]):\n    return items\n", encoding="utf-8"
        )
        scoped = commands.check("src/sample/core.py", config=offline)
        assert all(
            f.location is None or f.location.path == "src/sample/core.py" for f in scoped.findings
        )


class TestAiPath:
    @respx.mock
    def test_merges_model_findings_into_the_result(self, config):
        _connect(
            json.dumps(
                {
                    "summary": "Two problems found.",
                    "findings": [
                        {
                            "title": "Race condition on shared state",
                            "detail": "Two threads mutate `cache` without a lock.",
                            "severity": "high",
                            "line": 4,
                            "confidence": 0.8,
                        }
                    ],
                    "suggestions": [{"title": "Add a lock", "effort": "low"}],
                }
            )
        )
        result = commands.review("src/sample/core.py", config=config)
        assert result.summary == "Two problems found."
        assert result.provider == "openai"
        assert result.usage.total_tokens == 150

        ai = [f for f in result.findings if f.source.startswith("ai:")]
        assert len(ai) == 1
        assert ai[0].severity is Severity.HIGH
        assert ai[0].location.line == 4
        assert result.suggestions[0].title == "Add a lock"

    @respx.mock
    def test_a_malformed_finding_does_not_discard_the_others(self, config):
        # One bad entry in a list of three must not lose the other two.
        _connect(
            json.dumps(
                {
                    "summary": "ok",
                    "findings": [
                        {"title": "Real issue", "severity": "medium"},
                        {"detail": "no title, so unusable"},
                        {"title": "Another real issue", "severity": "bogus-severity"},
                    ],
                }
            )
        )
        result = commands.review("src/sample/core.py", config=config)
        ai = [f for f in result.findings if f.source.startswith("ai:")]
        assert {f.title for f in ai} == {"Real issue", "Another real issue"}
        # An unrecognised severity degrades to info rather than raising.
        assert any(f.severity is Severity.INFO for f in ai)

    @respx.mock
    def test_an_out_of_range_confidence_is_clamped_to_a_default(self, config):
        _connect(json.dumps({"findings": [{"title": "x", "confidence": 99}]}))
        result = commands.review("src/sample/core.py", config=config)
        ai = next(f for f in result.findings if f.source.startswith("ai:"))
        assert 0.0 <= ai.confidence <= 1.0

    @respx.mock
    def test_unstructured_output_is_kept_rather_than_discarded(self, config):
        _connect("This file looks fine to me, no issues.")
        result = commands.review("src/sample/core.py", config=config)
        assert result.metadata["unstructured"] is True
        assert "looks fine" in result.summary
        assert result.status is Status.WARNING

    @respx.mock
    def test_the_second_identical_call_is_served_from_cache(self, config):
        _connect(json.dumps({"summary": "cached me"}))
        commands.review("src/sample/core.py", config=config)
        calls_after_first = respx.calls.call_count

        second = commands.review("src/sample/core.py", config=config)
        assert respx.calls.call_count == calls_after_first  # no new request
        assert second.summary == "cached me"


class TestArtifactSafety:
    @respx.mock
    def test_artifacts_are_not_written_by_default(self, project, config):
        _connect(
            json.dumps({"summary": "fixed", "artifacts": {"src/sample/core.py": "# rewritten\n"}})
        )
        result = commands.fix("src/sample/core.py", config=config)
        assert result.artifacts["src/sample/core.py"] == "# rewritten\n"
        assert result.metadata["artifacts_written"] is False
        # The real file is untouched.
        assert "# rewritten" not in (project / "src" / "sample" / "core.py").read_text()
        assert "apply=True" in result.summary

    @respx.mock
    def test_artifacts_are_written_when_authorised(self, project, config):
        _connect(
            json.dumps({"summary": "fixed", "artifacts": {"src/sample/core.py": "# rewritten\n"}})
        )
        result = commands.fix("src/sample/core.py", apply=True, config=config)
        assert (project / "src" / "sample" / "core.py").read_text() == "# rewritten\n"
        assert result.metadata["artifacts_written"] == ["src/sample/core.py"]

    @respx.mock
    def test_the_original_is_backed_up_before_replacement(self, project, config):
        original = (project / "src" / "sample" / "core.py").read_text()
        _connect(json.dumps({"artifacts": {"src/sample/core.py": "# new\n"}}))
        commands.fix("src/sample/core.py", apply=True, config=config)

        backups = list((project / "src" / "sample").glob("core.py.vibe.bak*"))
        assert len(backups) == 1
        assert backups[0].read_text() == original

    @respx.mock
    def test_a_path_escaping_the_project_is_refused(self, project, config):
        _connect(json.dumps({"artifacts": {"../../../etc/evil.py": "pwned\n"}}))
        result = commands.fix("src/sample/core.py", apply=True, config=config)
        assert result.metadata["artifacts_written"] == []
        assert result.metadata["write_errors"]
        assert not (project.parent.parent / "etc" / "evil.py").exists()

    @respx.mock
    def test_empty_artifact_content_is_ignored(self, config):
        _connect(json.dumps({"artifacts": {"a.py": "", "b.py": "   "}}))
        assert commands.fix(config=config).artifacts == {}


class TestErrorContainment:
    def test_an_unknown_task_returns_an_errored_result(self, config):
        # Commands never raise for ordinary failure; the caller inspects .error.
        result = execute_task("not-a-real-task", config=config)
        assert result.status is Status.ERROR
        assert result.ok is False
        assert result.exit_code == 2
        assert result.error["code"] == "validation_error"

    def test_a_missing_project_root_returns_an_errored_result(self, tmp_path):
        config = Config.default(project_root=tmp_path).with_overrides(
            project_root=tmp_path / "does-not-exist"
        )
        result = execute_task("check", config=config)
        assert result.status is Status.ERROR
        assert "scanner" in result.error["code"]

    @respx.mock
    def test_a_provider_failure_becomes_an_errored_result(self, config):
        from vibewithai.auth import get_auth_manager

        respx.get("https://api.openai.com/v1/models").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        respx.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(500, json={"error": "boom"})
        )
        get_auth_manager().login(OPENAI_KEY)

        result = commands.review("src/sample/core.py", config=config)
        assert result.status is Status.ERROR
        assert result.error["remediation"]

    def test_execution_time_is_always_recorded(self, offline):
        assert commands.check(config=offline).execution_time > 0

    def test_a_target_outside_the_project_is_reported_clearly(self, config, tmp_path):
        stray = tmp_path / "elsewhere.py"
        stray.write_text("x = 1\n", encoding="utf-8")
        result = commands.explain(stray, config=config)
        assert result.status is Status.ERROR


class TestGitBackedCommands:
    def test_commit_reports_cleanly_outside_a_repository(self, config):
        result = commands.commit(config=config)
        assert result.status is Status.ERROR
        assert "git" in result.error["message"].lower()

    def test_changelog_reports_cleanly_outside_a_repository(self, config):
        result = commands.changelog(config=config)
        assert result.status is Status.ERROR
        assert "git" in result.error["message"].lower()

    def test_commit_skips_when_nothing_is_staged(self, project, config):
        for args in (
            ["init"],
            ["config", "user.email", "t@example.com"],
            ["config", "user.name", "Test"],
        ):
            subprocess.run(  # noqa: S603 - fixed argv, no shell
                ["git", *args],  # noqa: S607 - git resolved from PATH by design
                cwd=project,
                capture_output=True,
                check=False,
            )
        result = commands.commit(config=config)
        assert result.status is Status.SKIPPED
        assert "git add" in result.summary


class TestCoverageCommand:
    def test_reports_an_error_when_pytest_cannot_run(self, project, config, monkeypatch):
        # An empty project has no tests; the failure must be actionable, not a
        # traceback.
        monkeypatch.setattr("vibewithai.commands.api._run_coverage", lambda _config: None)
        result = commands.coverage(config=config)
        assert result.status is Status.ERROR
        assert "pytest" in result.error["remediation"]

    def test_scores_and_flags_under_covered_files(self, config, monkeypatch):
        monkeypatch.setattr(
            "vibewithai.commands.api._run_coverage",
            lambda _config: {
                "totals": {"percent_covered": 62.5, "num_statements": 80, "missing_lines": 30},
                "files": {
                    "src/sample/core.py": {
                        "summary": {"percent_covered": 20.0, "missing_lines": 24}
                    },
                    "src/sample/__init__.py": {
                        "summary": {"percent_covered": 100.0, "missing_lines": 0}
                    },
                },
            },
        )
        result = commands.coverage(config=config, min_percent=80.0)
        assert result.score == 62
        assert result.metrics["coverage_percent"] == 62.5
        assert result.status is Status.FAILED
        assert [f.location.path for f in result.findings] == ["src/sample/core.py"]

    def test_passes_when_coverage_meets_the_threshold(self, config, monkeypatch):
        monkeypatch.setattr(
            "vibewithai.commands.api._run_coverage",
            lambda _config: {
                "totals": {"percent_covered": 95.0, "num_statements": 100, "missing_lines": 5},
                "files": {},
            },
        )
        result = commands.coverage(config=config, min_percent=80.0)
        assert result.status is Status.SUCCESS
        assert result.passed


class TestPublicApiSurface:
    @pytest.mark.parametrize(
        "name",
        [
            "check",
            "review",
            "security",
            "optimize",
            "explain",
            "debug",
            "deploy",
            "fix",
            "refactor",
            "comment",
            "document",
            "readme",
            "test",
            "generate",
            "ask",
            "chat",
            "commit",
            "changelog",
            "coverage",
        ],
    )
    def test_every_command_is_exported(self, name):
        import vibewithai

        assert callable(getattr(vibewithai, name))

    @pytest.mark.parametrize("name", ["check", "review", "security", "optimize", "deploy"])
    def test_analysis_commands_return_a_result_offline(self, name, offline):
        result = getattr(commands, name)(config=offline)
        assert isinstance(result, CommandResult)
        assert result.command == name

    def test_generate_requires_a_description(self, config):
        with pytest.raises(TypeError):
            commands.generate()  # type: ignore[call-arg]

    def test_ask_requires_a_question(self, config):
        with pytest.raises(TypeError):
            commands.ask()  # type: ignore[call-arg]

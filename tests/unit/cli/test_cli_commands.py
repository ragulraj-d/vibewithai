"""Tests for the CLI's analysis, generation and setup commands.

The CLI is meant to be a thin renderer over the SDK, so these focus on the
translation layer: option parsing, exit codes, output formats and the
interactive wizard — not on re-testing analysis behaviour, which
``test_commands.py`` already covers.

Driven in-process through Typer's runner so failures show real tracebacks and
the code counts toward coverage.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from vibewithai.auth import reset_auth_manager
from vibewithai.cli import app
from vibewithai.providers import close_all_clients


@pytest.fixture(autouse=True)
def _clean():
    """Reset provider state between tests."""
    reset_auth_manager()
    yield
    reset_auth_manager()
    close_all_clients()


@pytest.fixture
def runner() -> CliRunner:
    """Return a Typer test runner."""
    return CliRunner()


@pytest.fixture
def flawed(project):
    """Add a file with a genuine high-severity defect, and return the project."""
    (project / "src" / "sample" / "risky.py").write_text(
        "def collect(items=[]):\n    items.append(1)\n    return items\n",
        encoding="utf-8",
    )
    return project


def _run(runner: CliRunner, *args: str):
    """Invoke the CLI with logging suppressed, so stdout stays parseable."""
    return runner.invoke(app, ["--quiet", *args])


def _flatten(output: str) -> str:
    """Collapse rendered terminal output into a single comparable string.

    `rich` wraps table cells at the terminal width and pads each fragment with
    box-drawing borders, so a phrase like "local, no key needed" can arrive as
    ``local, no │ │ key needed``. CI runs at a different width from a
    developer's shell, so any assertion on rendered text must ignore both.

    Args:
        output: Raw captured stdout.

    Returns:
        The text with box-drawing characters removed and whitespace collapsed.
    """
    stripped = "".join(" " if ch in "─│┌┐└┘├┤┬┴┼━┃┏┓┗┛┣┫┳┻╋" else ch for ch in output)
    return " ".join(stripped.split())


class TestAnalysisCommands:
    @pytest.mark.parametrize("command", ["check", "review", "security", "optimize", "deploy"])
    def test_each_command_runs_offline(self, runner, project, command):
        result = _run(runner, command, "--project-root", str(project), "--offline")
        assert result.exit_code in (0, 1), result.output

    def test_check_exits_zero_on_a_clean_scope(self, runner, project):
        result = _run(
            runner,
            "check",
            "src/sample/__init__.py",
            "--project-root",
            str(project),
            "--offline",
        )
        assert result.exit_code == 0

    def test_check_exits_one_on_a_blocking_finding(self, runner, flawed):
        result = _run(runner, "check", "--project-root", str(flawed), "--offline")
        assert result.exit_code == 1

    def test_fail_on_lowers_the_threshold(self, runner, project):
        # `info` findings exist in almost any project, so this must fail where
        # the default `high` threshold passes.
        strict = _run(
            runner, "check", "--project-root", str(project), "--offline", "--fail-on", "info"
        )
        assert strict.exit_code == 1

    def test_fail_on_rejects_an_unknown_severity(self, runner, project):
        result = _run(runner, "check", "--project-root", str(project), "--fail-on", "catastrophic")
        assert result.exit_code == 2
        assert "invalid --fail-on" in result.output

    def test_details_flag_is_accepted(self, runner, project):
        result = _run(runner, "check", "--project-root", str(project), "--offline", "--details")
        assert result.exit_code in (0, 1)


class TestOutputFormats:
    def test_json_output_is_parseable(self, runner, project):
        result = _run(
            runner, "check", "--project-root", str(project), "--offline", "--format", "json"
        )
        payload = json.loads(result.output)
        assert payload["command"] == "check"
        assert "findings" in payload
        assert isinstance(payload["score"], int)

    def test_markdown_output_has_a_heading(self, runner, project):
        result = _run(
            runner, "check", "--project-root", str(project), "--offline", "-f", "markdown"
        )
        assert "## " in result.output
        assert "vibewithai check" in result.output

    def test_html_output_is_a_complete_document(self, runner, project):
        result = _run(runner, "check", "--project-root", str(project), "--offline", "-f", "html")
        assert result.output.lstrip().startswith("<!doctype html>")
        assert "</html>" in result.output

    def test_an_unknown_format_exits_two(self, runner, project):
        result = _run(runner, "check", "--project-root", str(project), "--offline", "-f", "yaml")
        assert result.exit_code == 2
        assert "unknown format" in result.output.lower()


class TestFileScopedCommands:
    def test_explain_requires_a_target(self, runner):
        assert _run(runner, "explain").exit_code == 2

    def test_a_target_outside_the_project_errors(self, runner, project, tmp_path):
        stray = tmp_path / "stray.py"
        stray.write_text("x = 1\n", encoding="utf-8")
        result = _run(runner, "explain", str(stray), "--project-root", str(project))
        assert result.exit_code == 2
        assert "not part of the project" in result.output

    def test_debug_accepts_a_traceback_file(self, runner, project, tmp_path):
        trace = tmp_path / "trace.txt"
        trace.write_text('Traceback...\nKeyError: "user_id"\n', encoding="utf-8")
        result = _run(
            runner,
            "debug",
            "KeyError on login",
            "--traceback",
            str(trace),
            "--project-root",
            str(project),
            "--offline",
        )
        assert result.exit_code in (0, 1, 2)

    def test_debug_reports_an_unreadable_traceback_file(self, runner, project, tmp_path):
        result = _run(
            runner,
            "debug",
            "boom",
            "--traceback",
            str(tmp_path / "missing.txt"),
            "--project-root",
            str(project),
        )
        assert result.exit_code == 2
        assert "cannot read" in result.output


class TestGenerationCommandsAreSafe:
    @pytest.mark.parametrize(
        ("command", "extra"),
        [
            ("fix", []),
            ("document", []),
            ("readme", []),
            ("test", []),
            ("generate", ["a CRUD endpoint"]),
        ],
    )
    def test_nothing_is_written_without_yes(self, runner, project, command, extra):
        before = {p: p.read_bytes() for p in project.rglob("*.py")}
        _run(runner, command, *extra, "--project-root", str(project), "--offline")
        after = {p: p.read_bytes() for p in project.rglob("*.py")}
        assert before == after

    def test_refactor_requires_a_target(self, runner):
        assert _run(runner, "refactor").exit_code == 2


class TestGitCommands:
    def test_commit_reports_cleanly_outside_a_repository(self, runner, project):
        result = _run(runner, "commit", "--project-root", str(project))
        assert result.exit_code == 2
        assert "git" in result.output.lower()

    def test_changelog_reports_cleanly_outside_a_repository(self, runner, project):
        assert _run(runner, "changelog", "--project-root", str(project)).exit_code == 2


class TestAuthCommands:
    def test_login_with_no_credential_exits_two(self, runner):
        result = runner.invoke(app, ["--quiet", "login"], input="")
        assert result.exit_code == 2
        assert "vibewithai init" in result.output

    def test_logout_clears_the_session(self, runner):
        result = _run(runner, "logout")
        assert result.exit_code == 0
        assert "cleared" in result.output

    def test_logout_purge_removes_stored_credentials(self, runner):
        from vibewithai.config import CredentialStore

        CredentialStore().set("openai", "sk-proj-storedkeyvalue1")  # pragma: allowlist secret
        result = _run(runner, "logout", "--purge")
        assert result.exit_code == 0
        assert CredentialStore().providers() == []


class TestDiagnostics:
    def test_doctor_reports_each_check(self, runner):
        result = _run(runner, "doctor")
        assert result.exit_code == 0
        flat = _flatten(result.output)
        for label in ("python", "analyzers", "credentials", "cache"):
            assert label in flat

    def test_doctor_suggests_a_fix_when_no_credential_exists(self, runner):
        assert "vibewithai init" in _run(runner, "doctor").output

    def test_providers_lists_the_full_catalogue(self, runner):
        result = _run(runner, "providers")
        assert result.exit_code == 0
        flat = _flatten(result.output)
        for name in ("openai", "anthropic", "gemini", "ollama", "mistral"):
            assert name in flat

    def test_providers_marks_the_local_backend(self, runner):
        assert "local, no key needed" in _flatten(_run(runner, "providers").output)

    def test_tutorial_covers_the_command_groups(self, runner):
        result = _run(runner, "tutorial")
        assert result.exit_code == 0
        flat = _flatten(result.output)
        for group in ("Understand", "Improve", "Secure", "Create", "Ship"):
            assert group in flat

    def test_tutorial_states_the_safety_guarantees(self, runner):
        assert "never executed" in _run(runner, "tutorial").output

    def test_examples_shows_cli_and_python_usage(self, runner, project, monkeypatch):
        monkeypatch.chdir(project)
        result = _run(runner, "examples")
        assert result.exit_code == 0
        assert "vibewithai check" in result.output
        assert "import vibewithai" in result.output

    def test_examples_adapts_to_the_detected_framework(self, runner, project, monkeypatch):
        (project / "pyproject.toml").write_text(
            '[project]\nname = "s"\nversion = "0.1"\ndependencies = ["fastapi"]\n',
            encoding="utf-8",
        )
        monkeypatch.chdir(project)
        assert "FastAPI" in _run(runner, "examples").output


class TestInitWizard:
    def test_configure_later_leaves_no_credentials(self, runner, project, monkeypatch):
        from vibewithai.config import CredentialStore

        monkeypatch.chdir(project)
        result = runner.invoke(app, ["--quiet", "init"], input="3\n")
        assert result.exit_code == 0
        assert "Skipped" in result.output
        assert CredentialStore().providers() == []

    def test_reports_the_detected_project(self, runner, project, monkeypatch):
        monkeypatch.chdir(project)
        result = runner.invoke(app, ["--quiet", "init"], input="3\n")
        assert "Project detected" in result.output
        assert "Python modules" in result.output

    def test_local_choice_reports_a_missing_ollama(self, runner, project, monkeypatch):
        import httpx
        import respx

        monkeypatch.chdir(project)
        with respx.mock:
            respx.route().mock(side_effect=httpx.ConnectError("refused"))
            result = runner.invoke(app, ["--quiet", "init"], input="2\n")
        assert "No local Ollama found" in result.output
        assert "ollama.com" in result.output

    def test_an_empty_key_is_handled(self, runner, project, monkeypatch):
        monkeypatch.chdir(project)
        result = runner.invoke(app, ["--quiet", "init"], input="1\n\n")
        assert result.exit_code == 0
        assert "No key entered" in result.output

    def test_a_rejected_key_produces_friendly_guidance(self, runner, project, monkeypatch):
        import httpx
        import respx

        monkeypatch.chdir(project)
        with respx.mock:
            respx.route().mock(return_value=httpx.Response(401, json={"error": "nope"}))
            result = runner.invoke(app, ["--quiet", "init"], input="1\nsk-proj-badkeyvalue123\n")
        # Never a raw exception name; always reasons and a next step.
        assert "could not be verified" in result.output
        assert "Possible reasons" in result.output
        assert "AuthenticationError" not in result.output

    def test_ends_with_next_steps(self, runner, project, monkeypatch):
        monkeypatch.chdir(project)
        result = runner.invoke(app, ["--quiet", "init"], input="3\n")
        assert "You're ready" in result.output
        assert "vibewithai check" in result.output

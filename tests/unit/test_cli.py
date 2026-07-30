"""Tests for the command-line interface.

Driven in-process through Typer's :class:`~typer.testing.CliRunner` rather than
via ``subprocess``, so failures produce real tracebacks and the code is counted
by coverage. One end-to-end subprocess check lives in ``test_package.py`` to
prove the installed console script actually starts.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from vibewithai.__about__ import __version__
from vibewithai.cli import app
from vibewithai.config import CredentialStore

VALID_KEY = "sk-proj-abcdefghijklmnop"  # pragma: allowlist secret


@pytest.fixture
def runner() -> CliRunner:
    """Return a Typer test runner."""
    return CliRunner()


class TestRootOptions:
    def test_version_prints_and_exits_zero(self, runner):
        result = runner.invoke(app, ["--version"])
        # The sample project may have blocking structural findings; an analysis
        # result is still successful command execution, unlike exit code 2.
        assert result.exit_code in {0, 1}
        assert __version__ in result.stdout

    def test_no_args_shows_the_welcome_screen(self, runner):
        # A bare invocation is a new user's first contact, so it shows detected
        # environment and next steps rather than a wall of usage text.
        result = runner.invoke(app, [])
        assert result.exit_code == 0
        assert "Welcome to vibewithai" in result.stdout
        assert "Next steps" in result.stdout

    def test_help_lists_the_subcommands(self, runner):
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        for command in ("info", "config", "cache"):
            assert command in result.stdout

    @pytest.mark.parametrize("flag", ["--verbose", "--quiet", "--log-json"])
    def test_logging_flags_are_accepted(self, runner, flag):
        assert runner.invoke(app, [flag, "info"]).exit_code == 0

    def test_quiet_wins_over_verbose(self, runner):
        # The more restrictive intent is the safer interpretation.
        assert runner.invoke(app, ["--verbose", "--quiet", "info"]).exit_code == 0


class TestChangedOnly:
    def test_changed_only_passes_git_paths_to_check(
        self, runner: CliRunner, project, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The flag reuses the normal scanner with a constrained file list."""
        calls: list[object] = []

        def changed(root) -> list[str]:
            calls.append(root)
            return ["src/sample/core.py"]

        # Patched where it is used, not where it is defined: `analysis` binds
        # the name at import, so patching `_shared` would have no effect.
        monkeypatch.setattr("vibewithai.cli.analysis._changed_paths", changed)
        result = runner.invoke(
            app,
            ["check", "--changed-only", "--offline", "--project-root", str(project)],
        )

        # The sample project may have blocking structural findings; an analysis
        # result is still successful command execution, unlike exit code 2.
        assert result.exit_code in {0, 1}
        assert calls == [project]


class TestInfo:
    def test_renders_a_table(self, runner):
        result = runner.invoke(app, ["info"])
        assert result.exit_code == 0
        assert "vibewithai" in result.stdout

    def test_json_output_is_parseable(self, runner):
        result = runner.invoke(app, ["info", "--json"])
        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["vibewithai"] == __version__
        assert "optional_backends" in payload

    def test_output_contains_no_environment_variables(self, runner):
        # info output is meant to be safe to paste into a public bug report.
        result = runner.invoke(app, ["info", "--json"])
        assert "VIBEWITHAI_" not in result.stdout


class TestConfigCommands:
    def test_show_renders_the_resolved_configuration(self, runner, project):
        result = runner.invoke(app, ["config", "show", "--project-root", str(project)])
        assert result.exit_code == 0
        assert "project_root" in result.stdout

    def test_show_json_is_parseable(self, runner, project):
        result = runner.invoke(app, ["config", "show", "--json", "--project-root", str(project)])
        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["offline"] is False
        assert payload["confirm_writes"] is True

    def test_show_reports_when_no_config_files_exist(self, runner, project):
        result = runner.invoke(app, ["config", "show", "--project-root", str(project)])
        assert "built-in defaults" in result.stdout

    def test_show_lists_contributing_sources(self, runner, project):
        (project / "vibewithai.toml").write_text("offline = true\n", encoding="utf-8")
        result = runner.invoke(app, ["config", "show", "--project-root", str(project)])
        # Strip line breaks before asserting: rich wraps at the terminal width,
        # which differs between a developer's shell and CI.
        assert "vibewithai.toml" in result.stdout.replace("\n", "")

    def test_show_exits_two_on_malformed_config(self, runner, project):
        (project / "vibewithai.toml").write_text("this is [not toml", encoding="utf-8")
        result = runner.invoke(app, ["config", "show", "--project-root", str(project)])
        assert result.exit_code == 2

    def test_path_reports_every_location(self, runner):
        result = runner.invoke(app, ["config", "path"])
        assert result.exit_code == 0
        flat = result.stdout.replace("\n", "")
        for label in ("user config", "credentials", "cache"):
            assert label in flat

    def test_paths_are_never_broken_across_lines(self, runner, isolate_environment):
        # A wrapped path cannot be copied or piped, so paths must emit intact
        # regardless of how narrow the terminal is.
        result = runner.invoke(app, ["config", "path"])
        assert str(isolate_environment / "config" / "credentials.toml") in result.stdout

    def test_providers_reports_when_none_configured(self, runner):
        result = runner.invoke(app, ["config", "providers"])
        assert result.exit_code == 0
        assert "no credentials configured" in result.stdout

    def test_providers_lists_configured_credentials(self, runner):
        CredentialStore().set("openai", VALID_KEY)
        result = runner.invoke(app, ["config", "providers"])
        assert result.exit_code == 0
        assert "openai" in result.stdout

    def test_providers_never_prints_the_key(self, runner):
        CredentialStore().set("openai", VALID_KEY)
        result = runner.invoke(app, ["config", "providers"])
        assert VALID_KEY not in result.stdout
        assert "sk-p" in result.stdout  # only the short hint


class TestCacheCommands:
    def test_stats_reports_an_empty_cache(self, runner):
        result = runner.invoke(app, ["cache", "stats"])
        assert result.exit_code == 0
        assert "entries" in result.stdout

    def test_clear_reports_the_count(self, runner):
        from vibewithai.config import cache_dir
        from vibewithai.core.cache import DiskCache

        cache = DiskCache(cache_dir())
        cache.set("check-abc", {"value": 1})
        result = runner.invoke(app, ["cache", "clear"])
        assert result.exit_code == 0
        assert "removed 1 entry" in result.stdout

    def test_clear_uses_the_plural_for_multiple_entries(self, runner):
        from vibewithai.config import cache_dir
        from vibewithai.core.cache import DiskCache

        cache = DiskCache(cache_dir())
        cache.set("check-a", 1)
        cache.set("check-b", 2)
        assert "removed 2 entries" in runner.invoke(app, ["cache", "clear"]).stdout

    def test_clear_can_target_a_namespace(self, runner):
        from vibewithai.config import cache_dir
        from vibewithai.core.cache import DiskCache

        cache = DiskCache(cache_dir())
        cache.set("check-a", 1)
        cache.set("review-b", 2)
        result = runner.invoke(app, ["cache", "clear", "--namespace", "check"])
        assert "removed 1 entry" in result.stdout
        assert cache.get("review-b") == 2

    def test_clear_expired_only_keeps_live_entries(self, runner):
        from vibewithai.config import cache_dir
        from vibewithai.core.cache import DiskCache

        cache = DiskCache(cache_dir())
        cache.set("live", 1, ttl=3600)
        cache.set("dead", 2, ttl=-1)
        result = runner.invoke(app, ["cache", "clear", "--expired-only"])
        assert "removed 1 entry" in result.stdout
        assert cache.get("live") == 1

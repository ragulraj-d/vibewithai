"""Tests for how plugin analyzers get to run.

An installed analyzer that silently never runs is the failure mode worth
guarding against: nothing errors, results just quietly lack whatever the plugin
was for. So these tests are about defaults — what happens when the user
installs a plugin and changes no configuration at all.
"""

from __future__ import annotations

import pytest

from vibewithai.analysis import register_analyzer, run_analysis
from vibewithai.analysis.pipeline import _BUILTIN_ANALYZERS, _wanted
from vibewithai.config import Config
from vibewithai.models import Finding, Severity
from vibewithai.scanner import scan_project

PLUGIN = "acme-typecheck"


class FakePluginAnalyzer:
    """A registered analyzer that is not one of the built-ins."""

    name = PLUGIN

    def available(self) -> bool:
        return True

    def analyze(self, module, config) -> list[Finding]:
        return [
            Finding(
                title="Plugin finding",
                detail="produced by a plugin analyzer",
                severity=Severity.LOW,
                source=PLUGIN,
            )
        ]


@pytest.fixture
def plugin():
    """Register a plugin analyzer for the duration of one test."""
    from vibewithai.analysis import base

    register_analyzer(FakePluginAnalyzer())
    yield
    with base._lock:
        base._registry.pop(PLUGIN, None)


class TestSelectionRules:
    def test_a_configured_builtin_runs(self):
        assert _wanted("ruff", {"ruff"}, set(), explicit=False)

    def test_an_unconfigured_builtin_does_not(self):
        # Built-ins are opt-in: the default list is a considered choice.
        assert not _wanted("bandit", {"ruff"}, set(), explicit=False)

    def test_a_plugin_runs_without_being_configured(self):
        # Installing it was the explicit act. Requiring the name to be repeated
        # in config is the step everyone forgets.
        assert _wanted(PLUGIN, {"ruff"}, set(), explicit=False)

    def test_disable_silences_a_plugin(self):
        assert not _wanted(PLUGIN, {"ruff"}, {PLUGIN}, explicit=False)

    def test_disable_silences_a_builtin_too(self):
        assert not _wanted("ruff", {"ruff"}, {"ruff"}, explicit=False)

    def test_an_explicit_list_is_honoured_exactly(self):
        # A caller naming three analyzers means three, not three plus whatever
        # happens to be installed.
        assert not _wanted(PLUGIN, {"ruff"}, set(), explicit=True)

    def test_the_builtin_set_is_populated(self):
        # Guards the rule itself: an empty set would make every analyzer look
        # like a plugin and run unconditionally.
        assert {"ast", "ruff", "bandit"} <= _BUILTIN_ANALYZERS


class TestEndToEnd:
    def test_a_plugin_analyzer_runs_with_default_config(self, project, plugin):
        config = Config.default(project_root=project)
        report = run_analysis(scan_project(config=config), config)
        assert PLUGIN in report.analyzers_run

    def test_a_disabled_plugin_analyzer_does_not_run(self, project, plugin):
        config = Config.default(project_root=project)
        config = config.with_overrides()
        object.__setattr__(config.analysis, "disable", (PLUGIN,))
        report = run_analysis(scan_project(config=config), config)
        assert PLUGIN not in report.analyzers_run

    def test_its_findings_reach_the_report(self, project, plugin):
        config = Config.default(project_root=project)
        report = run_analysis(scan_project(config=config), config)
        assert any(f.source == PLUGIN for f in report.findings)


class TestDiscovery:
    def test_plugins_are_discovered_before_the_first_analysis(self, project, monkeypatch):
        # Import must stay side-effect free, so discovery is deferred — but it
        # has to actually happen, or the entry-point group is decoration.
        from vibewithai.analysis import pipeline

        monkeypatch.setattr(pipeline, "_plugins_loaded", False)
        called: list[bool] = []
        monkeypatch.setattr(
            "vibewithai.plugins.discover_plugins", lambda: called.append(True) or []
        )
        config = Config.default(project_root=project)
        run_analysis(scan_project(config=config), config)
        assert called == [True]

    def test_discovery_happens_only_once_per_process(self, project, monkeypatch):
        from vibewithai.analysis import pipeline

        monkeypatch.setattr(pipeline, "_plugins_loaded", False)
        calls: list[bool] = []
        monkeypatch.setattr("vibewithai.plugins.discover_plugins", lambda: calls.append(True) or [])
        config = Config.default(project_root=project)
        project_info = scan_project(config=config)
        run_analysis(project_info, config)
        run_analysis(project_info, config)
        assert len(calls) == 1

    def test_importing_the_package_does_not_discover_plugins(self):
        import subprocess
        import sys

        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import vibewithai, vibewithai.analysis as a; " "print(a.pipeline._plugins_loaded)",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "False"

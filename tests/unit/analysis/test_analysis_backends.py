"""Tests for analyzer registration and the external-tool adapters.

The external analyzers shell out to Ruff, Bandit and Radon. These tests exercise
the parts that matter and are cheap to get wrong: severity mapping, output
parsing, and — most importantly — that a missing, crashing, hanging or
gibberish-producing tool degrades to zero findings rather than breaking the run.
"""

from __future__ import annotations

import subprocess

import pytest

from vibewithai.analysis import base as analysis_base
from vibewithai.analysis.base import (
    all_analyzers,
    available_analyzers,
    get_analyzer,
    register_analyzer,
    resolve_path,
    severity_from,
)
from vibewithai.analysis.external import (
    BanditAnalyzer,
    RadonAnalyzer,
    RuffAnalyzer,
    _load_json,
    _relative,
    _ruff_severity,
    _run_tool,
)
from vibewithai.config import Config
from vibewithai.models import Finding, Severity
from vibewithai.scanner import scan_project


@pytest.fixture
def config(project) -> Config:
    """Return a configuration scoped to the sample project."""
    return Config.default(project_root=project)


@pytest.fixture
def modules(project, config):
    """Return the scanned modules of the sample project."""
    return scan_project(config=config).modules


class TestSeverityMapping:
    @pytest.mark.parametrize(
        ("label", "expected"),
        [
            ("CRITICAL", Severity.CRITICAL),
            ("blocker", Severity.CRITICAL),
            ("High", Severity.HIGH),
            ("error", Severity.HIGH),
            ("MEDIUM", Severity.MEDIUM),
            ("warning", Severity.MEDIUM),
            ("low", Severity.LOW),
            ("convention", Severity.LOW),
            ("info", Severity.INFO),
            ("note", Severity.INFO),
        ],
    )
    def test_maps_known_tool_labels(self, label, expected):
        assert severity_from(label) is expected

    def test_falls_back_for_an_unknown_label(self):
        assert severity_from("wibble") is Severity.LOW
        assert severity_from("wibble", Severity.HIGH) is Severity.HIGH

    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            ("S105", Severity.HIGH),  # bandit-derived security rules
            ("E902", Severity.HIGH),  # syntax errors
            ("F821", Severity.HIGH),  # undefined name
            ("B006", Severity.HIGH),  # mutable default
            ("F401", Severity.MEDIUM),  # unused import
            ("RUF100", Severity.MEDIUM),
            ("D103", Severity.INFO),  # documentation style
            ("ANN001", Severity.INFO),
            ("W291", Severity.LOW),
            ("", Severity.LOW),
        ],
    )
    def test_ruff_codes_map_by_rule_family(self, code, expected):
        # The prefix encodes the family, which is a far better severity signal
        # than the message text.
        assert _ruff_severity(code) is expected


class TestRegistry:
    def test_built_in_analyzers_are_registered(self):
        names = {a.name for a in all_analyzers()}
        assert {"ast", "secrets", "ruff", "bandit", "radon"} <= names

    def test_lookup_is_case_insensitive(self):
        assert get_analyzer("AST") is not None
        assert get_analyzer("  ruff  ") is not None

    def test_unknown_analyzers_return_none(self):
        assert get_analyzer("nope") is None

    def test_available_lists_only_runnable_backends(self):
        available = available_analyzers()
        assert "ast" in available  # stdlib only, always runnable
        assert all(get_analyzer(name).available() for name in available)

    def test_a_custom_analyzer_can_be_registered(self):
        class Marker:
            name = "marker"

            def available(self) -> bool:
                return True

            def analyze(self, module, config):
                return [Finding(title="marker ran", source="marker")]

        register_analyzer(Marker())
        try:
            assert "marker" in available_analyzers()
            assert get_analyzer("marker").analyze(None, None)[0].title == "marker ran"
        finally:
            analysis_base._registry.pop("marker", None)

    def test_a_broken_availability_check_does_not_break_discovery(self):
        class Exploding:
            name = "exploding"

            def available(self) -> bool:
                msg = "backend is on fire"
                raise RuntimeError(msg)

            def analyze(self, module, config):
                return []

        register_analyzer(Exploding())
        try:
            # Discovery must survive one misbehaving third-party analyzer.
            assert "exploding" not in available_analyzers()
            assert "ast" in available_analyzers()
        finally:
            analysis_base._registry.pop("exploding", None)


class TestPathResolution:
    def test_relativises_a_path_inside_the_root(self, tmp_path):
        assert _relative(str(tmp_path / "src" / "a.py"), tmp_path) == "src/a.py"

    def test_keeps_a_path_outside_the_root(self, tmp_path):
        outside = "/somewhere/else/a.py"
        assert _relative(outside, tmp_path) == outside

    def test_handles_an_empty_filename(self, tmp_path):
        assert _relative("", tmp_path) == ""

    def test_resolve_path_falls_back_to_the_module_path(self, modules, tmp_path):
        module = modules[0]
        # A root the module is not under: the recorded path is used as-is.
        assert resolve_path(module, tmp_path / "elsewhere") == module.path


class TestToolFailureIsNeverFatal:
    def test_a_missing_tool_returns_no_output(self, config, monkeypatch):
        monkeypatch.setattr("vibewithai.analysis.external._resolve", lambda _tool: None)
        assert _run_tool(["ruff", "check"], config.project_root, "ruff") is None

    def test_a_timeout_returns_no_output(self, config, monkeypatch):
        def explode(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(cmd="ruff", timeout=1)

        monkeypatch.setattr(subprocess, "run", explode)
        assert _run_tool(["ruff", "check"], config.project_root, "ruff") is None

    def test_a_missing_executable_returns_no_output(self, config, monkeypatch):
        monkeypatch.setattr("vibewithai.analysis.external._resolve", lambda _t: ("ruff",))

        def explode(*_args, **_kwargs):
            raise FileNotFoundError

        monkeypatch.setattr(subprocess, "run", explode)
        assert _run_tool(["ruff", "check"], config.project_root, "ruff") is None

    def test_an_os_error_returns_no_output(self, config, monkeypatch):
        monkeypatch.setattr("vibewithai.analysis.external._resolve", lambda _t: ("ruff",))

        def explode(*_args, **_kwargs):
            raise OSError("exec format error")

        monkeypatch.setattr(subprocess, "run", explode)
        assert _run_tool(["ruff", "check"], config.project_root, "ruff") is None

    def test_malformed_json_is_reported_and_discarded(self, captured_logs):
        assert _load_json("{not json", "ruff") is None
        assert any("invalid JSON" in r.getMessage() for r in captured_logs)

    def test_empty_output_yields_nothing(self):
        assert _load_json("", "ruff") is None
        assert _load_json(None, "ruff") is None


class TestExternalAnalyzers:
    @pytest.mark.parametrize("analyzer", [RuffAnalyzer(), BanditAnalyzer(), RadonAnalyzer()])
    def test_no_targets_means_no_findings(self, analyzer, config):
        assert analyzer.analyze_many([], config) == []

    @pytest.mark.parametrize("analyzer", [RuffAnalyzer(), BanditAnalyzer(), RadonAnalyzer()])
    def test_unavailable_backend_yields_no_findings(self, analyzer, config, modules, monkeypatch):
        monkeypatch.setattr("vibewithai.analysis.external._resolve", lambda _t: None)
        assert analyzer.analyze_many(modules, config) == []

    @pytest.mark.parametrize("analyzer", [RuffAnalyzer(), BanditAnalyzer(), RadonAnalyzer()])
    def test_unexpected_output_shape_yields_no_findings(
        self, analyzer, config, modules, monkeypatch
    ):
        # A tool that changes its JSON shape between versions must not crash us.
        monkeypatch.setattr(
            "vibewithai.analysis.external._run_tool", lambda *_a, **_k: '"a string"'
        )
        assert analyzer.analyze_many(modules, config) == []

    def test_ruff_parses_a_diagnostic(self, config, modules, monkeypatch):
        payload = (
            '[{"code": "F401", "message": "unused import `os`",'
            f' "filename": "{modules[0].absolute}",'
            ' "location": {"row": 3, "column": 1}, "fix": null}]'
        )
        monkeypatch.setattr("vibewithai.analysis.external._run_tool", lambda *_a, **_k: payload)
        findings = RuffAnalyzer().analyze_many(modules, config)
        assert len(findings) == 1
        assert findings[0].rule_id == "F401"
        assert findings[0].location.line == 3
        assert findings[0].location.column == 0  # ruff is 1-indexed, we are 0
        assert findings[0].severity is Severity.MEDIUM

    def test_bandit_downgrades_low_confidence_results(self, config, modules, monkeypatch):
        # A high-severity, low-confidence result that blocks a build gets the
        # whole tool switched off, so it is capped at medium.
        payload = (
            '{"results": [{"issue_text": "possible hardcoded password",'
            ' "issue_severity": "HIGH", "issue_confidence": "LOW",'
            f' "filename": "{modules[0].absolute}", "line_number": 5,'
            ' "test_id": "B105"}]}'
        )
        monkeypatch.setattr("vibewithai.analysis.external._run_tool", lambda *_a, **_k: payload)
        finding = BanditAnalyzer().analyze_many(modules, config)[0]
        assert finding.severity is Severity.MEDIUM
        assert finding.confidence == 0.4
        assert finding.rule_id == "B105"

    def test_bandit_keeps_high_confidence_severity(self, config, modules, monkeypatch):
        payload = (
            '{"results": [{"issue_text": "exec used", "issue_severity": "HIGH",'
            f' "issue_confidence": "HIGH", "filename": "{modules[0].absolute}",'
            ' "line_number": 2, "test_id": "B102"}]}'
        )
        monkeypatch.setattr("vibewithai.analysis.external._run_tool", lambda *_a, **_k: payload)
        finding = BanditAnalyzer().analyze_many(modules, config)[0]
        assert finding.severity is Severity.HIGH
        assert finding.confidence == 1.0

    def test_radon_flags_only_poor_maintainability(self, config, modules, monkeypatch):
        payload = (
            '{"good.py": {"mi": 85.0, "rank": "A"},'
            ' "bad.py": {"mi": 14.2, "rank": "C"},'
            ' "awful.py": {"mi": 3.0, "rank": "C"}}'
        )
        monkeypatch.setattr("vibewithai.analysis.external._run_tool", lambda *_a, **_k: payload)
        findings = RadonAnalyzer().analyze_many(modules, config)
        paths = {f.location.path for f in findings}
        assert paths == {"bad.py", "awful.py"}
        # The worse score is the more severe finding.
        by_path = {f.location.path: f.severity for f in findings}
        assert by_path["awful.py"] > by_path["bad.py"]

    def test_radon_ignores_entries_without_a_score(self, config, modules, monkeypatch):
        monkeypatch.setattr(
            "vibewithai.analysis.external._run_tool",
            lambda *_a, **_k: '{"broken.py": {"error": "could not parse"}}',
        )
        assert RadonAnalyzer().analyze_many(modules, config) == []

    def test_single_file_analyze_delegates_to_the_batch_path(self, config, modules, monkeypatch):
        seen: list[int] = []

        def capture(_argv, _cwd, _tool):
            seen.append(1)
            return "[]"

        monkeypatch.setattr("vibewithai.analysis.external._run_tool", capture)
        RuffAnalyzer().analyze(modules[0], config)
        assert seen == [1]

    def test_a_module_that_failed_to_parse_is_not_sent_to_a_tool(
        self, config, project, monkeypatch
    ):
        (project / "src" / "sample" / "broken.py").write_text("def (:", encoding="utf-8")
        scanned = scan_project(config=config).modules
        broken = [m for m in scanned if not m.ok]
        assert broken

        captured: list[list[str]] = []

        def capture(argv, _cwd, _tool):
            captured.append(list(argv))
            return "[]"

        monkeypatch.setattr("vibewithai.analysis.external._run_tool", capture)
        RuffAnalyzer().analyze_many(broken, config)
        # Nothing to lint, so no subprocess at all.
        assert captured == []


class TestToolResolution:
    def test_prefers_an_executable_on_path(self, monkeypatch):
        from vibewithai.analysis import external

        external._resolve.cache_clear()
        monkeypatch.setattr(external.shutil, "which", lambda _t: "/usr/bin/ruff")
        assert external._resolve("ruff") == ("/usr/bin/ruff",)
        external._resolve.cache_clear()

    def test_falls_back_to_the_running_interpreter(self, monkeypatch):
        # A tool installed in a virtualenv that is not on PATH is the common
        # case for `python -m` invocations; PATH alone would miss it.
        import sys

        from vibewithai.analysis import external

        external._resolve.cache_clear()
        monkeypatch.setattr(external.shutil, "which", lambda _t: None)
        monkeypatch.setattr("vibewithai.core.runtime.is_installed", lambda _m: True)
        assert external._resolve("ruff") == (sys.executable, "-m", "ruff")
        external._resolve.cache_clear()

    def test_reports_absence_when_neither_works(self, monkeypatch):
        from vibewithai.analysis import external

        external._resolve.cache_clear()
        monkeypatch.setattr(external.shutil, "which", lambda _t: None)
        monkeypatch.setattr("vibewithai.core.runtime.is_installed", lambda _m: False)
        assert external._resolve("ruff") is None
        external._resolve.cache_clear()

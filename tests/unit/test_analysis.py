"""Tests for deterministic analysis and its cache boundary."""

from __future__ import annotations

from dataclasses import replace

from vibewithai.analysis.builtin import SecretAnalyzer
from vibewithai.analysis.pipeline import run_analysis
from vibewithai.config import Config
from vibewithai.core.cache import DiskCache
from vibewithai.scanner import scan_project


def test_secret_analyzer_flags_credentials_but_allows_examples(project) -> None:
    """Illustrative placeholders must not make normal documentation noisy."""
    target = project / "src" / "sample" / "keys.py"
    target.write_text(
        'API_KEY = "sk-proj-Q7m9Z2xK4vN8pR3tL6wY5cD1hJ0sF"\n'
        'EXAMPLE = "sk-proj-your-key-here"  # pragma: allowlist secret\n',
        encoding="utf-8",
    )
    config = Config.default(project_root=project)
    info = scan_project(project, config=config)
    module = info.module_for("src/sample/keys.py")
    assert module is not None
    findings = SecretAnalyzer().analyze(module, config)
    assert len(findings) == 1
    assert findings[0].rule_id is not None
    assert findings[0].rule_id.startswith("VW")


def test_second_analysis_uses_cached_per_file_results(project, tmp_path) -> None:
    """Content-addressed cache entries avoid rerunning unchanged local checks."""
    config = Config.default(project_root=project)
    config = config.with_overrides(analysis=replace(config.analysis, analyzers=("ast",)))
    info = scan_project(project, config=config)
    cache = DiskCache(tmp_path / "cache")
    first = run_analysis(info, config, cache=cache)
    second = run_analysis(info, config, cache=cache)
    assert first.files_analyzed > 0
    assert second.files_cached > 0


def test_missing_optional_backends_are_skipped(project, monkeypatch) -> None:
    """Optional tool absence is partial analysis, not an execution failure."""
    config = Config.default(project_root=project)
    info = scan_project(project, config=config)
    monkeypatch.setattr("vibewithai.analysis.external.RuffAnalyzer.available", lambda self: False)
    report = run_analysis(info, config)
    assert "ruff" in report.analyzers_skipped

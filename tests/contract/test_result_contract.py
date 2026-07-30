"""Tests for the unified result contract.

Every command returns the same object, so these assert the shape holds for all
of them — not just the one that happened to be implemented last. The backward
compatibility tests matter as much as the new ones: `execution_time` was public
before `duration` existed.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from vibewithai.commands import api as commands
from vibewithai.config import Config
from vibewithai.models import (
    CommandResult,
    Finding,
    ResultSource,
    Severity,
    Status,
    TokenUsage,
)


@pytest.fixture
def offline(project) -> Config:
    """A configuration that never contacts a provider."""
    return Config.default(project_root=project).with_overrides(offline=True)


class TestNewAccessors:
    def test_duration_aliases_execution_time(self):
        result = CommandResult(command="check", execution_time=1.25)
        assert result.duration == 1.25

    def test_files_reads_from_metrics(self):
        result = CommandResult(command="check")
        result.add_metric("files", 42)
        assert result.files == 42

    def test_files_is_zero_when_nothing_was_scanned(self):
        assert CommandResult(command="ask").files == 0

    def test_cost_usd_converts_the_decimal_for_display(self):
        result = CommandResult(command="review", estimated_cost=Decimal("0.0032"))
        assert result.cost_usd == pytest.approx(0.0032)

    def test_cost_usd_is_none_when_the_model_is_unpriced(self):
        # None means "unknown", which is a different claim from "free".
        assert CommandResult(command="review").cost_usd is None

    def test_estimated_cost_stays_a_decimal_for_arithmetic(self):
        result = CommandResult(command="review", estimated_cost=Decimal("0.01"))
        assert result.estimated_cost * 3 == Decimal("0.03")


class TestWarnings:
    def test_warnings_start_empty(self):
        assert CommandResult(command="check").warnings == []

    def test_add_warning_records_the_message(self):
        result = CommandResult(command="check")
        result.add_warning("ruff is not installed")
        assert result.warnings == ["ruff is not installed"]

    def test_duplicate_warnings_are_not_repeated(self):
        result = CommandResult(command="check")
        result.add_warning("same")
        result.add_warning("same")
        assert len(result.warnings) == 1

    def test_empty_warnings_are_ignored(self):
        result = CommandResult(command="check")
        result.add_warning("")
        assert result.warnings == []

    def test_warnings_are_distinct_from_findings(self):
        # A warning is about the run; a finding is about the user's code.
        result = CommandResult(command="check")
        result.add_warning("an analyzer was skipped")
        result.add_finding(Finding(title="a real problem in your code"))
        assert len(result.warnings) == 1
        assert len(result.findings) == 1


class TestResultSource:
    def test_a_cache_replay_reports_cache(self):
        result = CommandResult(command="review", provider="openai", cache_hit=True)
        assert result.derive_source() is ResultSource.CACHE

    def test_static_only_reports_static(self):
        result = CommandResult(command="check")
        result.add_metric("files", 10)
        result.add_finding(Finding(title="x", source="ruff"))
        assert result.derive_source() is ResultSource.STATIC

    def test_ai_only_reports_ai(self):
        result = CommandResult(command="ask", provider="openai")
        assert result.derive_source() is ResultSource.AI

    def test_both_contributing_reports_mixed(self):
        result = CommandResult(command="review", provider="openai")
        result.add_metric("files", 10)
        result.add_finding(Finding(title="x", source="ruff"))
        result.add_finding(Finding(title="y", source="ai:openai"))
        assert result.derive_source() is ResultSource.MIXED

    def test_nothing_contributing_reports_none(self):
        assert CommandResult(command="check").derive_source() is ResultSource.NONE

    def test_source_distinguishes_evidence_kinds(self):
        # The whole point: a caller can weigh a result without walking findings.
        assert ResultSource.STATIC != ResultSource.AI


class TestSerialisation:
    def test_every_new_field_is_serialised(self):
        result = CommandResult(
            command="review",
            provider="openai",
            model="gpt-4o-mini",
            estimated_cost=Decimal("0.0042"),
            cache_hit=True,
            source=ResultSource.CACHE,
            execution_time=1.5,
        )
        result.add_metric("files", 7)
        result.add_warning("context was truncated")

        payload = result.to_dict()
        assert payload["source"] == "cache"
        assert payload["cache_hit"] is True
        assert payload["estimated_cost"] == pytest.approx(0.0042)
        assert payload["warnings"] == ["context was truncated"]
        assert payload["files"] == 7
        assert payload["duration"] == pytest.approx(1.5)

    def test_the_payload_is_json_serialisable(self):
        # Decimal is not JSON-native; cost_usd exists so this cannot regress.
        result = CommandResult(command="review", estimated_cost=Decimal("0.0042"))
        assert json.loads(result.to_json())["estimated_cost"] == pytest.approx(0.0042)

    def test_an_unpriced_result_serialises_cost_as_null_not_zero(self):
        payload = json.loads(CommandResult(command="review").to_json())
        assert payload["estimated_cost"] is None


class TestBackwardCompatibility:
    def test_execution_time_still_exists(self):
        assert CommandResult(command="c", execution_time=2.0).execution_time == 2.0

    def test_execution_time_is_still_serialised(self):
        assert "execution_time" in CommandResult(command="c").to_dict()

    def test_existing_fields_are_untouched(self):
        result = CommandResult(command="check", summary="s", score=90)
        payload = result.to_dict()
        for key in ("command", "status", "summary", "score", "findings", "metrics", "usage"):
            assert key in payload

    def test_new_fields_have_safe_defaults(self):
        # Code written before these existed must keep working unchanged.
        result = CommandResult(command="check")
        assert result.warnings == []
        assert result.cache_hit is False
        assert result.estimated_cost is None
        assert result.source is ResultSource.NONE


class TestEveryCommandPopulatesTheContract:
    @pytest.mark.parametrize("name", ["check", "review", "security", "optimize", "deploy"])
    def test_analysis_commands_report_consistent_metadata(self, name, offline):
        result = getattr(commands, name)(config=offline)

        assert result.command == name
        assert result.duration > 0
        assert result.files > 0
        assert result.source is not ResultSource.NONE
        assert isinstance(result.warnings, list)
        assert isinstance(result.cache_hit, bool)
        assert "files" in result.metrics

    def test_an_offline_run_is_reported_as_static(self, offline):
        result = commands.check(config=offline)
        assert result.source is ResultSource.STATIC
        assert result.provider is None
        assert result.estimated_cost is None

    def test_a_missing_analyzer_produces_a_warning_not_a_failure(self, offline, monkeypatch):
        monkeypatch.setattr("vibewithai.analysis.external._resolve", lambda _t: None)
        result = commands.check(config=offline)
        assert result.ok
        assert any("pip install" in w for w in result.warnings)


class TestUsageAccounting:
    def test_usage_is_present_even_with_no_provider(self):
        assert CommandResult(command="check").usage.total_tokens == 0

    def test_usage_sums_correctly(self):
        result = CommandResult(command="review", usage=TokenUsage(100, 50, 20))
        assert result.usage.total_tokens == 150
        assert result.to_dict()["usage"]["cached_tokens"] == 20


class TestVerdictFields:
    def test_score_and_status_agree_for_an_assessment(self, offline):
        result = commands.check(config=offline)
        assert result.score is not None
        if result.findings_at_or_above(Severity.HIGH):
            assert result.status is Status.FAILED
            assert result.score < 100

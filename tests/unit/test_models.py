"""Tests for the structured result models."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vibewithai.exceptions import ValidationError, VibeError
from vibewithai.models import (
    CommandResult,
    Finding,
    Severity,
    SourceLocation,
    Status,
    Suggestion,
    TokenUsage,
    merge_usage,
    result_timer,
)


class TestSeverity:
    def test_rank_ordering_is_by_severity_not_spelling(self):
        # The regression this guards: str's lexicographic order puts "critical"
        # before "high", which would silently invert every quality gate.
        assert Severity.CRITICAL > Severity.HIGH
        assert Severity.CRITICAL >= Severity.HIGH
        assert Severity.LOW < Severity.MEDIUM
        assert Severity.LOW <= Severity.MEDIUM
        assert not Severity.INFO > Severity.CRITICAL

    def test_max_selects_most_severe(self):
        assert max([Severity.LOW, Severity.CRITICAL, Severity.MEDIUM]) is Severity.CRITICAL

    def test_sorted_order_matches_rank(self):
        assert sorted(Severity) == [
            Severity.INFO,
            Severity.LOW,
            Severity.MEDIUM,
            Severity.HIGH,
            Severity.CRITICAL,
        ]

    def test_comparison_with_non_severity_is_not_implemented(self):
        assert Severity.HIGH.__lt__("high") is NotImplemented
        assert Severity.HIGH.__ge__(3) is NotImplemented

    def test_is_a_string_enum(self):
        assert Severity.HIGH == "high"
        assert f"{Severity.HIGH}" == "high"


class TestStatus:
    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            (Status.SUCCESS, 0),
            (Status.SKIPPED, 0),
            (Status.WARNING, 0),
            (Status.FAILED, 1),
            (Status.ERROR, 2),
        ],
    )
    def test_exit_codes(self, status, expected):
        assert status.exit_code == expected


class TestSourceLocation:
    def test_str_renders_editor_clickable_path(self):
        assert str(SourceLocation(path="app.py", line=42)) == "app.py:42"
        assert str(SourceLocation(path="app.py")) == "app.py"

    def test_from_path_relativises_against_root(self):
        location = SourceLocation.from_path("/proj/src/app.py", root=Path("/proj"), line=3)
        assert location.path == "src/app.py"

    def test_from_path_keeps_absolute_when_outside_root(self):
        location = SourceLocation.from_path("/other/app.py", root=Path("/proj"))
        assert location.path == "/other/app.py"

    def test_rejects_zero_and_negative_lines(self):
        with pytest.raises(ValidationError, match="1-indexed"):
            SourceLocation(path="a.py", line=0)
        with pytest.raises(ValidationError):
            SourceLocation(path="a.py", end_line=-5)

    def test_rejects_negative_column(self):
        with pytest.raises(ValidationError, match="column"):
            SourceLocation(path="a.py", column=-1)

    def test_rejects_end_line_before_line(self):
        with pytest.raises(ValidationError, match="precede"):
            SourceLocation(path="a.py", line=10, end_line=5)

    def test_accepts_equal_line_and_end_line(self):
        assert SourceLocation(path="a.py", line=7, end_line=7).end_line == 7

    def test_to_dict_omits_unset_fields(self):
        assert SourceLocation(path="a.py", line=1).to_dict() == {"path": "a.py", "line": 1}

    def test_is_hashable_and_frozen(self):
        location = SourceLocation(path="a.py", line=1)
        assert {location, SourceLocation(path="a.py", line=1)} == {location}
        with pytest.raises(AttributeError):
            location.path = "b.py"  # type: ignore[misc]


class TestFinding:
    def test_rejects_blank_title(self):
        with pytest.raises(ValidationError, match="non-empty"):
            Finding(title="   ")

    @pytest.mark.parametrize("confidence", [-0.1, 1.1, 2.0])
    def test_rejects_out_of_range_confidence(self, confidence):
        with pytest.raises(ValidationError, match=r"\[0.0, 1.0\]"):
            Finding(title="ok", confidence=confidence)

    @pytest.mark.parametrize(
        ("severity", "blocking"),
        [
            (Severity.INFO, False),
            (Severity.LOW, False),
            (Severity.MEDIUM, False),
            (Severity.HIGH, True),
            (Severity.CRITICAL, True),
        ],
    )
    def test_is_blocking_threshold(self, severity, blocking):
        assert Finding(title="x", severity=severity).is_blocking is blocking

    def test_to_dict_is_json_serialisable(self):
        finding = Finding(
            title="Hardcoded secret",
            severity=Severity.CRITICAL,
            location=SourceLocation(path="a.py", line=2),
            rule_id="B105",
            source="bandit",
            tags=("security",),
        )
        payload = finding.to_dict()
        assert json.loads(json.dumps(payload))["severity"] == "critical"
        assert payload["tags"] == ["security"]


class TestSuggestion:
    def test_rejects_blank_title(self):
        with pytest.raises(ValidationError):
            Suggestion(title="")

    def test_rejects_unknown_effort(self):
        with pytest.raises(ValidationError, match="low"):
            Suggestion(title="x", effort="enormous")

    @pytest.mark.parametrize("effort", ["low", "medium", "high"])
    def test_accepts_known_efforts(self, effort):
        assert Suggestion(title="x", effort=effort).effort == effort


class TestTokenUsage:
    def test_total_is_prompt_plus_completion(self):
        assert TokenUsage(prompt_tokens=10, completion_tokens=5).total_tokens == 15

    def test_addition_is_field_wise(self):
        total = TokenUsage(1, 2, 3) + TokenUsage(10, 20, 30)
        assert (total.prompt_tokens, total.completion_tokens, total.cached_tokens) == (11, 22, 33)

    def test_addition_with_other_type_is_not_implemented(self):
        assert TokenUsage().__add__("nope") is NotImplemented  # type: ignore[arg-type]

    def test_merge_usage_handles_sequences_and_mappings(self):
        items = [TokenUsage(1, 1), TokenUsage(2, 2)]
        assert merge_usage(items).total_tokens == 6
        assert merge_usage({"a": items[0], "b": items[1]}).total_tokens == 6

    def test_merge_usage_of_empty_is_zero(self):
        assert merge_usage([]).total_tokens == 0


class TestCommandResult:
    def test_rejects_blank_command(self):
        with pytest.raises(ValidationError):
            CommandResult(command=" ")

    def test_rejects_out_of_range_score(self):
        with pytest.raises(ValidationError, match=r"\[0, 100\]"):
            CommandResult(command="check", score=101)

    def test_ok_distinguishes_execution_from_findings(self):
        # A command that ran correctly but found problems still "worked", even
        # when those problems are blocking. Only ERROR means the tool broke.
        assert CommandResult(command="c", status=Status.WARNING).ok is True
        assert CommandResult(command="c", status=Status.FAILED).ok is True
        assert CommandResult(command="c", status=Status.SKIPPED).ok is True
        assert CommandResult(command="c", status=Status.ERROR).ok is False

    def test_passed_is_the_quality_gate_not_ok(self):
        failed = CommandResult(command="c", status=Status.FAILED)
        assert failed.ok is True  # it ran
        assert failed.passed is False  # but the verdict is bad
        assert failed.exit_code == 1

    def test_passed_is_stricter_than_ok(self):
        warning = CommandResult(command="c", status=Status.WARNING)
        assert warning.ok is True
        assert warning.passed is False

    def test_bool_follows_ok(self):
        assert bool(CommandResult(command="c", status=Status.SUCCESS))
        assert bool(CommandResult(command="c", status=Status.FAILED))
        assert not bool(CommandResult(command="c", status=Status.ERROR))

    def test_iterable_and_sized_over_findings(self):
        result = CommandResult(command="c")
        result.extend_findings([Finding(title="a"), Finding(title="b")])
        assert len(result) == 2
        assert [f.title for f in result] == ["a", "b"]

    def test_counts_by_severity_covers_every_level(self):
        result = CommandResult(command="c")
        result.add_finding(Finding(title="a", severity=Severity.HIGH))
        result.add_finding(Finding(title="b", severity=Severity.HIGH))
        counts = result.counts_by_severity
        assert counts["high"] == 2
        assert counts["info"] == 0
        assert set(counts) == {s.value for s in Severity}

    def test_highest_severity_is_none_when_empty(self):
        assert CommandResult(command="c").highest_severity is None

    def test_findings_at_or_above_sorts_most_severe_first(self):
        result = CommandResult(command="c")
        result.extend_findings(
            [
                Finding(title="low", severity=Severity.LOW),
                Finding(title="crit", severity=Severity.CRITICAL),
                Finding(title="high", severity=Severity.HIGH),
            ]
        )
        titles = [f.title for f in result.findings_at_or_above(Severity.HIGH)]
        assert titles == ["crit", "high"]

    def test_derive_status_success_when_no_findings(self):
        assert CommandResult(command="c").derive_status() is Status.SUCCESS

    def test_derive_status_warning_below_threshold(self):
        result = CommandResult(command="c")
        result.add_finding(Finding(title="x", severity=Severity.MEDIUM))
        assert result.derive_status() is Status.WARNING

    def test_derive_status_failed_at_threshold(self):
        result = CommandResult(command="c")
        result.add_finding(Finding(title="x", severity=Severity.HIGH))
        assert result.derive_status() is Status.FAILED

    def test_derive_status_respects_custom_threshold(self):
        result = CommandResult(command="c")
        result.add_finding(Finding(title="x", severity=Severity.LOW))
        assert result.derive_status(blocking=Severity.LOW) is Status.FAILED

    def test_derive_status_never_masks_an_execution_error(self):
        result = CommandResult(command="c", status=Status.ERROR)
        result.add_finding(Finding(title="x", severity=Severity.LOW))
        assert result.derive_status() is Status.ERROR

    def test_derive_score_penalises_by_severity(self):
        result = CommandResult(command="c")
        result.add_finding(Finding(title="x", severity=Severity.CRITICAL))
        assert result.derive_score() == 75
        result.add_finding(Finding(title="y", severity=Severity.MEDIUM))
        assert result.derive_score() == 70

    def test_derive_score_clamps_at_zero(self):
        result = CommandResult(command="c")
        result.extend_findings(
            [Finding(title=f"f{i}", severity=Severity.CRITICAL) for i in range(10)]
        )
        assert result.derive_score() == 0

    def test_derive_score_ignores_info_findings(self):
        result = CommandResult(command="c")
        result.add_finding(Finding(title="note", severity=Severity.INFO))
        assert result.derive_score() == 100

    def test_add_metric_validates_input(self):
        result = CommandResult(command="c")
        result.add_metric("files", 12)
        assert result.metrics == {"files": 12.0}
        with pytest.raises(ValidationError):
            result.add_metric(" ", 1)
        with pytest.raises(ValidationError):
            result.add_metric("flag", True)  # type: ignore[arg-type]

    def test_from_error_preserves_vibe_error_details(self):
        error = VibeError("boom", remediation="do the thing", context={"a": 1})
        result = CommandResult.from_error("check", error, execution_time=1.5)
        assert result.status is Status.ERROR
        assert result.ok is False
        assert result.confidence == 0.0
        assert result.execution_time == 1.5
        assert result.error is not None
        assert result.error["remediation"] == "do the thing"

    def test_from_error_wraps_unexpected_exceptions(self):
        result = CommandResult.from_error("check", RuntimeError("kaboom"))
        assert result.error is not None
        assert result.error["code"] == "unexpected_error"
        assert "kaboom" in result.summary

    def test_to_dict_round_trips_through_json(self):
        result = CommandResult(command="review", summary="ok", score=88)
        result.add_finding(Finding(title="f", location=SourceLocation(path="a.py", line=1)))
        result.add_suggestion(Suggestion(title="s"))
        result.add_metric("files", 3)
        payload = json.loads(result.to_json())
        assert payload["command"] == "review"
        assert payload["score"] == 88
        assert payload["metrics"] == {"files": 3.0}
        assert payload["counts_by_severity"]["info"] == 1

    def test_to_dict_can_omit_artifacts(self):
        result = CommandResult(command="document", artifacts={"README.md": "# hi"})
        assert "artifacts" in result.to_dict()
        assert "artifacts" not in result.to_dict(include_artifacts=False)

    def test_str_is_a_compact_one_liner(self):
        rendered = str(CommandResult(command="check", summary="all good"))
        assert "check" in rendered
        assert "all good" in rendered
        assert "\n" not in rendered

    def test_str_omits_the_tally_when_there_are_no_findings(self):
        # `print(vibewithai.ask(...))` should read as an answer, not a report.
        assert "findings" not in str(CommandResult(command="ask", summary="Python is..."))

    def test_str_includes_the_tally_when_there_are_findings(self):
        result = CommandResult(command="check")
        result.add_finding(Finding(title="x"))
        assert "1 findings" in str(result)

    def test_text_exposes_the_answer_directly(self):
        result = CommandResult(command="ask", summary="Python is a language.")
        assert result.text == "Python is a language."


class TestResultTimer:
    def test_records_elapsed_and_applies_to_result(self):
        result = CommandResult(command="c")
        with result_timer() as timer:
            pass
        timer.apply(result)
        assert timer.elapsed >= 0.0
        assert result.execution_time >= 0.0

    def test_records_elapsed_even_when_the_block_raises(self):
        with pytest.raises(RuntimeError), result_timer() as timer:
            raise RuntimeError("boom")
        assert timer.elapsed >= 0.0

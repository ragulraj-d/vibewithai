"""Tests for the formats CI systems consume.

These reports are read by machines with no tolerance for a malformed file: a
SARIF document GitHub rejects, or JUnit XML a parser refuses, means the whole
run silently reports nothing. So the tests check that the output actually parses
and carries the fields the consumer relies on, not merely that it was produced.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET

import pytest

from vibewithai.models import CommandResult, Finding, Severity, SourceLocation, Status
from vibewithai.reports import FORMATS, render
from vibewithai.reports.ci import (
    _fingerprint,
    _gh,
    _rule_id,
    render_github,
    render_junit,
    render_sarif,
)


def _finding(**kwargs) -> Finding:
    base = {
        "title": "Unused import",
        "detail": "`os` is imported but never used.",
        "severity": Severity.LOW,
        "location": SourceLocation(path="src/app.py", line=12),
        "rule_id": "F401",
        "source": "ruff",
    }
    return Finding(**{**base, **kwargs})


@pytest.fixture
def result() -> CommandResult:
    out = CommandResult(command="check", summary="2 issues found.")
    out.add_finding(_finding())
    out.add_finding(
        _finding(
            title="Hardcoded password",
            detail="A credential is committed in source.",
            severity=Severity.CRITICAL,
            location=SourceLocation(path="src/auth.py", line=40, end_line=42),
            rule_id="B105",
            source="bandit",
        )
    )
    out.derive_status(blocking=Severity.HIGH)
    return out


class TestSarifStructure:
    def test_it_is_valid_json(self, result):
        assert json.loads(render_sarif(result))

    def test_it_declares_the_version_and_schema(self, result):
        doc = json.loads(render_sarif(result))
        assert doc["version"] == "2.1.0"
        assert "sarif-schema-2.1.0" in doc["$schema"]

    def test_every_finding_becomes_a_result(self, result):
        doc = json.loads(render_sarif(result))
        assert len(doc["runs"][0]["results"]) == 2

    def test_results_point_at_their_rule_by_index(self, result):
        run = json.loads(render_sarif(result))["runs"][0]
        rules = run["tool"]["driver"]["rules"]
        for entry in run["results"]:
            assert rules[entry["ruleIndex"]]["id"] == entry["ruleId"]

    def test_the_location_survives(self, result):
        run = json.loads(render_sarif(result))["runs"][0]
        physical = run["results"][0]["locations"][0]["physicalLocation"]
        assert physical["artifactLocation"]["uri"] == "src/app.py"
        assert physical["region"]["startLine"] == 12

    def test_a_line_range_is_carried(self, result):
        run = json.loads(render_sarif(result))["runs"][0]
        critical = next(r for r in run["results"] if r["level"] == "error")
        assert critical["locations"][0]["physicalLocation"]["region"]["endLine"] == 42

    def test_an_empty_result_is_still_valid(self):
        # An empty run is how a consumer learns that old alerts are fixed.
        doc = json.loads(render_sarif(CommandResult(command="check")))
        assert doc["runs"][0]["results"] == []

    def test_a_finding_without_a_location_omits_locations(self):
        out = CommandResult(command="check")
        out.add_finding(Finding(title="Project-wide problem", severity=Severity.MEDIUM))
        entry = json.loads(render_sarif(out))["runs"][0]["results"][0]
        assert "locations" not in entry

    def test_windows_paths_become_uris(self):
        out = CommandResult(command="check")
        out.add_finding(_finding(location=SourceLocation(path="src\\app.py", line=1)))
        run = json.loads(render_sarif(out))["runs"][0]
        uri = run["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
        assert uri == "src/app.py"


class TestSarifSeverity:
    @pytest.mark.parametrize(
        ("severity", "level"),
        [
            (Severity.CRITICAL, "error"),
            (Severity.HIGH, "error"),
            (Severity.MEDIUM, "warning"),
            (Severity.LOW, "note"),
            (Severity.INFO, "note"),
        ],
    )
    def test_severity_maps_to_a_sarif_level(self, severity, level):
        out = CommandResult(command="check")
        out.add_finding(_finding(severity=severity))
        assert json.loads(render_sarif(out))["runs"][0]["results"][0]["level"] == level

    def test_security_severity_distinguishes_what_level_cannot(self):
        # SARIF has four levels; GitHub sorts the Security tab on this instead.
        out = CommandResult(command="check")
        out.add_finding(_finding(severity=Severity.CRITICAL, rule_id="C1"))
        out.add_finding(_finding(severity=Severity.HIGH, rule_id="H1"))
        rules = json.loads(render_sarif(out))["runs"][0]["tool"]["driver"]["rules"]
        scores = [float(r["properties"]["security-severity"]) for r in rules]
        assert scores[0] > scores[1]


class TestSarifRules:
    def test_repeated_findings_share_one_rule(self):
        out = CommandResult(command="check")
        for line in (1, 2, 3):
            out.add_finding(_finding(location=SourceLocation(path="a.py", line=line)))
        run = json.loads(render_sarif(out))["runs"][0]
        assert len(run["tool"]["driver"]["rules"]) == 1
        assert len(run["results"]) == 3

    def test_a_rule_id_includes_its_source(self):
        assert _rule_id(_finding()) == "ruff/F401"

    def test_a_finding_without_a_rule_id_gets_a_stable_slug(self):
        # AI findings have no rule id, but must still group.
        derived = _rule_id(_finding(rule_id=None, source="ai:openai"))
        assert derived == "ai:openai/unused-import"
        assert " " not in derived


class TestSarifFingerprints:
    def test_every_result_carries_one(self, result):
        run = json.loads(render_sarif(result))["runs"][0]
        assert all("partialFingerprints" in r for r in run["results"])

    def test_the_fingerprint_ignores_the_line_number(self):
        # Editing above a problem shifts every line below it. A fingerprint that
        # moved would close and reopen the same alert on unrelated commits.
        a = _fingerprint(_finding(location=SourceLocation(path="a.py", line=10)))
        b = _fingerprint(_finding(location=SourceLocation(path="a.py", line=400)))
        assert a == b

    def test_a_different_file_fingerprints_differently(self):
        a = _fingerprint(_finding(location=SourceLocation(path="a.py", line=1)))
        b = _fingerprint(_finding(location=SourceLocation(path="b.py", line=1)))
        assert a != b


class TestJunit:
    def test_it_is_well_formed_xml(self, result):
        assert ET.fromstring(render_junit(result)) is not None  # noqa: S314 - our own output

    def test_blocking_findings_are_failures(self, result):
        root = ET.fromstring(render_junit(result))  # noqa: S314
        assert root.get("failures") == "1"

    def test_findings_below_the_gate_are_skipped_not_failed(self, result):
        # A low-severity note should not turn a build red on its own.
        root = ET.fromstring(render_junit(result))  # noqa: S314
        assert root.get("skipped") == "1"

    def test_the_gate_matches_the_one_the_verdict_used(self):
        # A report that fails different findings than the exit code did makes
        # the quality gate look arbitrary.
        out = CommandResult(command="check")
        out.add_finding(_finding(severity=Severity.MEDIUM))
        out.derive_status(blocking=Severity.MEDIUM)
        root = ET.fromstring(render_junit(out))  # noqa: S314
        assert root.get("failures") == "1"

    def test_findings_are_grouped_by_file(self, result):
        root = ET.fromstring(render_junit(result))  # noqa: S314
        names = {suite.get("name") for suite in root.findall("testsuite")}
        assert names == {"src/app.py", "src/auth.py"}

    def test_a_clean_run_still_reports_one_case(self):
        # A suite with zero tests reads as "no results", which is
        # indistinguishable from a run that never happened.
        out = CommandResult(command="check", summary="No issues found.")
        root = ET.fromstring(render_junit(out))  # noqa: S314
        assert root.get("tests") == "1"
        assert root.get("failures") == "0"

    def test_an_errored_run_is_an_error_not_a_failure(self):
        out = CommandResult(command="check", status=Status.ERROR, summary="Provider unreachable.")
        out.error = {"code": "provider_error", "message": "Provider unreachable."}
        root = ET.fromstring(render_junit(out))  # noqa: S314
        assert root.get("errors") == "1"
        assert root.find(".//error") is not None

    def test_markup_in_a_finding_is_escaped(self):
        out = CommandResult(command="check")
        out.add_finding(_finding(detail='Use <script> & "quotes" carefully'))
        root = ET.fromstring(render_junit(out))  # noqa: S314
        # `or` is wrong on Elements: one with no children is falsey.
        node = root.find(".//failure")
        if node is None:
            node = root.find(".//skipped")
        assert "<script>" in "".join(node.itertext())

    def test_control_characters_do_not_break_the_document(self):
        # One stray byte must not cost the whole report.
        out = CommandResult(command="check")
        out.add_finding(_finding(title="Bad \x00\x08 title", severity=Severity.HIGH))
        root = ET.fromstring(render_junit(out))  # noqa: S314
        assert root.get("failures") == "1"


class TestGithubCommands:
    def test_a_finding_becomes_an_annotation(self, result):
        lines = render_github(result).splitlines()
        assert any(line.startswith("::error file=src/auth.py,line=40") for line in lines)

    @pytest.mark.parametrize(
        ("severity", "level"),
        [
            (Severity.CRITICAL, "error"),
            (Severity.MEDIUM, "warning"),
            (Severity.INFO, "notice"),
        ],
    )
    def test_severity_maps_to_a_workflow_level(self, severity, level):
        out = CommandResult(command="check")
        out.add_finding(_finding(severity=severity))
        assert render_github(out).startswith(f"::{level} ")

    def test_a_summary_line_is_always_emitted(self):
        out = CommandResult(command="check", summary="All clear.")
        assert "::notice title=check::All clear." in render_github(out)

    def test_a_failing_result_summarises_as_an_error(self):
        out = CommandResult(command="check", status=Status.FAILED, summary="Gate failed.")
        assert "::error title=check::" in render_github(out)

    def test_newlines_are_escaped_so_the_command_survives(self):
        # A raw newline ends the command and swallows the rest of the message.
        assert _gh("line one\nline two") == "line one%0Aline two"

    def test_colons_and_commas_are_escaped(self):
        # Both are command syntax; unescaped they truncate the annotation.
        assert _gh("a:b,c") == "a%3Ab%2Cc"

    def test_percent_is_escaped_first(self):
        # Escaping it last would double-escape the sequences added before it.
        assert _gh("100%") == "100%25"

    def test_a_multiline_detail_stays_on_one_line(self, result):
        out = CommandResult(command="check")
        out.add_finding(_finding(detail="first\nsecond\nthird"))
        assert len(render_github(out).strip().splitlines()) == 2


class TestRegistration:
    @pytest.mark.parametrize("fmt", ["sarif", "junit", "junit-xml", "github"])
    def test_the_format_is_registered(self, fmt, result):
        assert fmt in FORMATS
        assert render(result, fmt)

    def test_the_format_name_is_case_insensitive(self, result):
        assert render(result, "SARIF")

    def test_junit_xml_is_an_alias_for_junit(self, result):
        assert render(result, "junit-xml") == render(result, "junit")


class TestChangedOnlyForCiCost:
    """`review --changed-only` is what makes a per-PR AI review affordable."""

    @pytest.mark.parametrize("command", ["check", "review", "security"])
    def test_the_flag_exists_on_the_commands_ci_runs(self, command):
        # Read from the command's declared parameters, not its rendered help.
        # Rich styles an option name per hyphen-separated run, so under a
        # colour-emitting terminal `--changed-only` reaches the buffer as three
        # escape-wrapped fragments and no substring search finds it.
        from typer.main import get_command

        from vibewithai.cli import app

        group = get_command(app)
        options = {opt for param in group.commands[command].params for opt in param.opts}
        assert "--changed-only" in options

    @pytest.mark.parametrize("command", ["review", "security"])
    def test_the_api_accepts_paths(self, command):
        import inspect

        from vibewithai import commands

        assert "paths" in inspect.signature(getattr(commands, command)).parameters

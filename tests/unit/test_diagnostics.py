"""Tests for self-diagnosis and the plugin surface.

`doctor()` exists as data rather than printed lines so the same answers reach a
terminal, a CI log and a bug report without being re-derived. The tests here are
mostly about that contract: it never raises, it distinguishes "needs attention"
from "cannot work", and it says how to fix what it found.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

import vibewithai
from vibewithai.capabilities import EXPLANATORY
from vibewithai.cli import app
from vibewithai.diagnostics import Check, Diagnosis, doctor
from vibewithai.exceptions import ValidationError
from vibewithai.plugins import register
from vibewithai.prompts import TASKS, TaskSpec


class TestCheck:
    def test_a_passing_check_carries_no_remediation(self):
        # Probes supply the fix beside the condition; it is cleared when there
        # is nothing to fix, so a non-empty value always means "do this".
        check = Check(name="x", ok=True, detail="fine", remediation="do something")
        assert check.remediation == ""

    def test_a_failing_check_keeps_its_remediation(self):
        check = Check(name="x", ok=False, detail="broken", remediation="do something")
        assert check.remediation == "do something"

    def test_it_serialises(self):
        payload = Check(name="x", ok=False, detail="d", remediation="r").to_dict()
        assert payload == {
            "name": "x",
            "ok": False,
            "detail": "d",
            "remediation": "r",
            "severity": "warning",
        }


class TestDiagnosis:
    def test_ok_requires_every_check_to_pass(self):
        report = Diagnosis(checks=[Check("a", True, ""), Check("b", False, "")])
        assert not report.ok

    def test_usable_ignores_non_fatal_failures(self):
        # A missing optional analyzer is worth reporting and does not stop
        # anything working. Conflating the two makes a healthy install look
        # broken.
        report = Diagnosis(checks=[Check("analyzers", False, "", severity="warning")])
        assert not report.ok
        assert report.usable

    def test_usable_is_false_when_something_fatal_failed(self):
        report = Diagnosis(checks=[Check("python", False, "", severity="error")])
        assert not report.usable

    def test_failures_are_ordered_most_serious_first(self):
        report = Diagnosis(
            checks=[
                Check("a", False, "", severity="info"),
                Check("b", False, "", severity="error"),
                Check("c", False, "", severity="warning"),
            ]
        )
        assert [c.name for c in report.failures] == ["b", "c", "a"]

    def test_it_is_truthy_when_healthy(self):
        assert Diagnosis(checks=[Check("a", True, "")])
        assert not Diagnosis(checks=[Check("a", False, "")])

    def test_it_is_iterable(self):
        report = Diagnosis(checks=[Check("a", True, ""), Check("b", True, "")])
        assert [c.name for c in report] == ["a", "b"]


class TestDoctor:
    def test_it_runs_and_returns_a_diagnosis(self):
        assert isinstance(doctor(), Diagnosis)

    def test_it_checks_the_things_support_asks_about(self):
        names = {c.name for c in doctor()}
        assert {"python", "analyzers", "credentials", "cache"} <= names

    def test_it_serialises_to_json(self):
        assert json.loads(json.dumps(doctor().to_dict()))["checks"]

    def test_a_probe_that_raises_becomes_a_reported_check(self, monkeypatch):
        # A tool that crashes while explaining a crash is worse than useless.
        monkeypatch.setattr(
            "vibewithai.config.CredentialStore",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk on fire")),
        )
        report = doctor()
        credentials = next(c for c in report if c.name == "credentials")
        assert not credentials.ok
        assert "disk on fire" in credentials.detail

    def test_python_is_treated_as_fatal(self):
        python = next(c for c in doctor() if c.name == "python")
        assert python.severity == "error"

    def test_missing_credentials_are_not_fatal(self):
        # Static analysis is the foundation and needs no provider.
        credentials = next(c for c in doctor() if c.name == "credentials")
        assert credentials.severity == "warning"

    def test_it_is_exported_from_the_package_root(self):
        assert vibewithai.doctor is doctor


class TestDoctorCli:
    def test_it_renders_every_check(self):
        result = CliRunner().invoke(app, ["doctor"])
        assert "python" in result.output
        assert "analyzers" in result.output

    def test_json_output_is_parseable(self):
        result = CliRunner().invoke(app, ["doctor", "--format", "json"])
        assert json.loads(result.output)["checks"]

    def test_a_usable_install_exits_zero(self):
        # Works as a container health check.
        assert CliRunner().invoke(app, ["doctor"]).exit_code == 0


class TestPluginSurface:
    def test_a_task_can_be_added(self):
        spec = TaskSpec(name="acme_lint", summary="s", instruction="i", capabilities=EXPLANATORY)
        try:
            register(task=spec)
            assert TASKS["acme_lint"] is spec
        finally:
            TASKS.pop("acme_lint", None)

    def test_a_registered_task_runs_on_the_normal_engine(self):
        from vibewithai.prompts import task_for

        spec = TaskSpec(name="acme_lint", summary="s", instruction="i", capabilities=EXPLANATORY)
        try:
            register(task=spec)
            assert task_for("acme_lint") is spec
        finally:
            TASKS.pop("acme_lint", None)

    def test_a_plugin_cannot_shadow_a_builtin_task(self):
        # Redefining `check` would change a documented command invisibly.
        with pytest.raises(ValidationError, match="already exists"):
            register(task=TaskSpec(name="check", summary="s", instruction="i"))

    def test_an_empty_task_name_is_refused(self):
        with pytest.raises(ValidationError, match="cannot be empty"):
            register(task=TaskSpec(name="  ", summary="s", instruction="i"))

    def test_an_event_sink_can_be_added(self):
        from vibewithai.events import EventKind, get_event_bus, reset_event_bus

        seen = []
        try:
            register(event_sink=seen.append)
            get_event_bus().emit(EventKind.WARNING, "test", detail="x")
            assert seen
        finally:
            reset_event_bus()

    def test_a_plugin_cannot_shadow_a_builtin_format(self):
        with pytest.raises(ValidationError, match="already registered"):
            register(report_format="sarif", renderer=lambda r: "")

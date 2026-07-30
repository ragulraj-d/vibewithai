"""Tests for the capability registry.

The registry exists so the execution engine never branches on a command's name.
These tests protect that property directly: one asserts the engine contains no
such branch, and another asserts every task declares a coherent set. Together
they mean a new command is a table entry, not an engine edit.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from vibewithai import capabilities as caps_module
from vibewithai.capabilities import (
    ASSESSMENT,
    CONVERSATIONAL,
    GENERATIVE,
    LOCAL_ONLY,
    Capabilities,
    Capability,
    ScopePolicy,
)
from vibewithai.commands import engine
from vibewithai.exceptions import ValidationError
from vibewithai.prompts import TASKS


class TestCapabilities:
    def test_of_builds_a_set(self):
        caps = Capabilities.of(Capability.AI, Capability.PROJECT)
        assert Capability.AI in caps
        assert Capability.VERDICT not in caps

    def test_is_immutable(self):
        caps = Capabilities.of(Capability.AI)
        with pytest.raises(AttributeError):
            caps.add(Capability.PROJECT)  # type: ignore[attr-defined]

    def test_union_returns_capabilities_not_a_bare_frozenset(self):
        # Otherwise `GENERATIVE | {Capability.STREAMING}` loses the accessors,
        # which is exactly how the task table composes sets.
        merged = GENERATIVE | {Capability.STREAMING}
        assert isinstance(merged, Capabilities)
        assert merged.supports_streaming

    def test_parse_accepts_members_and_strings(self):
        caps = Capabilities.parse(["ai", Capability.PROJECT, "STREAMING"])
        assert caps == Capabilities.of(Capability.AI, Capability.PROJECT, Capability.STREAMING)

    def test_parse_rejects_an_unknown_name_with_the_valid_options(self):
        with pytest.raises(ValidationError, match="unknown capability"):
            Capabilities.parse(["telepathy"])

    def test_iteration_is_declaration_ordered_not_hash_ordered(self):
        # Rendering capabilities must be deterministic across processes.
        caps = Capabilities.of(Capability.APPLY, Capability.AI, Capability.PROJECT)
        assert list(caps) == [Capability.PROJECT, Capability.AI, Capability.APPLY]

    def test_describe_is_stable_and_readable(self):
        assert Capabilities.of(Capability.AI).describe() == "ai"
        assert Capabilities.of().describe() == "none"

    @pytest.mark.parametrize(
        ("accessor", "member"),
        [
            ("needs_project", Capability.PROJECT),
            ("needs_ai", Capability.AI),
            ("works_offline", Capability.OFFLINE),
            ("produces_verdict", Capability.VERDICT),
            ("supports_streaming", Capability.STREAMING),
            ("is_cacheable", Capability.CACHEABLE),
            ("produces_artifacts", Capability.ARTIFACT),
            ("can_apply", Capability.APPLY),
            ("supports_diff", Capability.DIFF),
            ("supports_session", Capability.SESSION),
        ],
    )
    def test_every_capability_has_a_matching_accessor(self, accessor, member):
        assert getattr(Capabilities.of(member), accessor) is True
        assert getattr(Capabilities.of(), accessor) is False

    def test_no_capability_lacks_an_accessor(self):
        # A member added without an accessor would be invisible at call sites.
        accessors = {
            name for name, value in vars(Capabilities).items() if isinstance(value, property)
        }
        assert len(accessors) == len(Capability)


class TestPresets:
    def test_assessment_produces_a_verdict_and_works_offline(self):
        assert ASSESSMENT.produces_verdict
        assert ASSESSMENT.works_offline
        assert not ASSESSMENT.produces_artifacts

    def test_conversational_streams_and_has_no_verdict(self):
        assert CONVERSATIONAL.supports_streaming
        assert CONVERSATIONAL.supports_session
        assert not CONVERSATIONAL.produces_verdict

    def test_generative_can_write_and_has_no_verdict(self):
        assert GENERATIVE.produces_artifacts
        assert GENERATIVE.can_apply
        assert not GENERATIVE.produces_verdict

    def test_local_only_needs_no_provider(self):
        assert not LOCAL_ONLY.needs_ai
        assert LOCAL_ONLY.works_offline


class TestTaskDeclarations:
    def test_every_task_declares_capabilities(self):
        for name, spec in TASKS.items():
            assert isinstance(spec.capabilities, Capabilities), name
            assert spec.capabilities, f"{name} declares none"

    @pytest.mark.parametrize("name", sorted(TASKS))
    def test_capabilities_are_internally_consistent(self, name):
        caps = TASKS[name].capabilities

        # Producing files without permission to write them is meaningless.
        if caps.produces_artifacts:
            assert caps.can_apply, f"{name} produces artifacts but cannot apply"

        # A verdict is derived from findings, which requires the project.
        if caps.produces_verdict:
            assert caps.needs_project, f"{name} produces a verdict without the project"

        # Nothing can be cached or streamed if no provider is ever called.
        if not caps.needs_ai:
            assert not caps.is_cacheable, f"{name} caches a response it never makes"
            assert not caps.supports_streaming, f"{name} streams without a provider"

        # Streaming a partially-received JSON object of findings helps nobody.
        if caps.supports_streaming:
            assert not caps.produces_verdict, f"{name} streams a structured verdict"

    def test_scope_policy_matches_the_capability_set(self):
        for name, spec in TASKS.items():
            if spec.scope_policy is ScopePolicy.ALWAYS_PROJECT:
                assert spec.capabilities.needs_project, name
            if spec.scope_policy is ScopePolicy.INFERRED:
                # Inferred scope means PROJECT is decided per call, so it must
                # not be declared statically.
                assert not spec.capabilities.needs_project, name

    def test_only_conversational_tasks_infer_their_scope(self):
        inferred = {n for n, s in TASKS.items() if s.scope_policy is ScopePolicy.INFERRED}
        assert inferred == {"ask", "chat"}

    def test_check_stays_local_so_the_flagship_command_is_free(self):
        # `check` runs on every commit for many users. Giving it the AI
        # capability would silently put a per-run cost on the most-used entry
        # point; `review` is the AI-backed counterpart.
        assert not TASKS["check"].capabilities.needs_ai
        assert TASKS["check"].capabilities.works_offline
        assert TASKS["review"].capabilities.needs_ai


class TestBackwardCompatibility:
    """The pre-capability flags were public; they must keep working."""

    @pytest.mark.parametrize(
        ("name", "attribute", "expected"),
        [
            ("check", "needs_ai", False),
            ("check", "assessment", True),
            ("review", "needs_ai", True),
            ("review", "assessment", True),
            ("ask", "assessment", False),
            ("fix", "produces_artifacts", True),
            ("security", "produces_artifacts", False),
        ],
    )
    def test_legacy_flags_still_report_the_original_values(self, name, attribute, expected):
        assert getattr(TASKS[name], attribute) is expected

    def test_legacy_flags_are_derived_not_stored(self):
        # Stored duplicates would drift from the capability set.
        from dataclasses import fields

        stored = {f.name for f in fields(TASKS["check"])}
        assert "needs_ai" not in stored
        assert "assessment" not in stored
        assert "produces_artifacts" not in stored


class TestEngineIsDataDriven:
    def test_the_engine_never_branches_on_a_command_name(self):
        source = Path(inspect.getfile(engine)).read_text(encoding="utf-8")
        for forbidden in ('command == "', "command == '", 'name == "', "spec.name =="):
            assert forbidden not in source, f"engine branches on a name: {forbidden}"

    def test_the_engine_reads_capabilities_rather_than_ad_hoc_flags(self):
        source = Path(inspect.getfile(engine)).read_text(encoding="utf-8")
        assert "spec.capabilities" in source
        for legacy in ("spec.assessment", "spec.needs_ai", "spec.produces_artifacts"):
            assert legacy not in source, f"engine still reads the legacy flag {legacy}"

    def test_a_new_task_needs_no_engine_change(self):
        # Adding a command is a table entry: build one and confirm the engine's
        # decision points resolve from its capabilities alone.
        from vibewithai.prompts import TaskSpec

        spec = TaskSpec(
            name="hypothetical",
            summary="A command that did not exist when the engine was written",
            instruction="Do the thing.",
            capabilities=Capabilities.of(Capability.AI, Capability.STREAMING),
            scope_policy=ScopePolicy.ALWAYS_GENERAL,
        )
        assert spec.needs_ai
        assert not spec.assessment
        assert not spec.produces_artifacts
        assert spec.capabilities.supports_streaming


class TestModuleSurface:
    def test_exports_are_explicit(self):
        assert set(caps_module.__all__) == {
            "Capabilities",
            "Capability",
            "ProviderPolicy",
            "ScopePolicy",
        }

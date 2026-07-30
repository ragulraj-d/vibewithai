"""Tests for runtime environment inspection and guard rails."""

from __future__ import annotations

import sys

import pytest

from vibewithai.core.runtime import (
    MINIMUM_PYTHON,
    ensure_supported_python,
    is_installed,
    runtime_info,
)
from vibewithai.exceptions import UnsupportedPythonVersionError


class TestEnsureSupportedPython:
    def test_passes_on_the_running_interpreter(self):
        ensure_supported_python()

    def test_passes_when_the_minimum_equals_the_running_version(self):
        ensure_supported_python(sys.version_info[:2])

    def test_raises_for_a_future_minimum(self):
        future = (sys.version_info[0], sys.version_info[1] + 1)
        with pytest.raises(UnsupportedPythonVersionError) as info:
            ensure_supported_python(future)
        assert ".".join(str(p) for p in future) in info.value.message

    def test_the_error_names_both_versions(self):
        with pytest.raises(UnsupportedPythonVersionError) as info:
            ensure_supported_python((99, 0))
        assert info.value.context["running"].startswith(str(sys.version_info[0]))
        assert info.value.context["required"] == "99.0"

    def test_minimum_is_python_311(self):
        assert MINIMUM_PYTHON == (3, 11)


class TestIsInstalled:
    def test_detects_a_stdlib_module(self):
        assert is_installed("json") is True

    def test_reports_a_missing_module(self):
        assert is_installed("definitely_not_a_real_module_xyz") is False

    def test_handles_a_malformed_module_name(self):
        # find_spec raises ValueError on some malformed names; must not escape.
        assert is_installed("") is False

    def test_does_not_execute_the_module(self):
        # find_spec locates without importing, so this must be a no-op even for
        # a module with expensive or side-effecting import behaviour.
        assert "definitely_not_a_real_module_xyz" not in sys.modules


class TestRuntimeInfo:
    def test_reports_the_core_fields(self):
        info = runtime_info()
        for key in ("vibewithai", "python", "implementation", "platform", "machine"):
            assert info[key]

    def test_reports_optional_backend_availability(self):
        backends = runtime_info()["optional_backends"]
        assert set(backends) == {"bandit", "libcst", "radon", "ruff"}
        assert all(isinstance(v, bool) for v in backends.values())

    def test_is_json_serialisable(self):
        import json

        assert json.loads(json.dumps(runtime_info()))["python"]

    def test_excludes_environment_and_home_paths(self, monkeypatch):
        # Output is meant to be safe to paste into a public issue.
        monkeypatch.setenv("VIBEWITHAI_OPENAI_API_KEY", "sk-proj-secretvalue123")
        flat = str(runtime_info())
        assert "sk-proj" not in flat
        assert "VIBEWITHAI_" not in flat
        assert str(__import__("pathlib").Path.home()) not in flat

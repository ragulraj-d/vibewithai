"""Tests for the exception hierarchy.

The contract these lock down: every error is catchable by category, carries a
stable ``code``, and offers an actionable ``remediation``. Downstream code and
the CLI's exit-code mapping both depend on that.
"""

from __future__ import annotations

import pytest

from vibewithai import exceptions as exc_module
from vibewithai.exceptions import (
    AnalyzerNotAvailableError,
    ConfigurationError,
    ConfirmationRequiredError,
    FileAccessError,
    InvalidConfigurationError,
    InvalidCredentialsError,
    MissingConfigurationError,
    MissingCredentialsError,
    NetworkError,
    ProviderError,
    ProviderNotFoundError,
    RateLimitError,
    TimeoutError,
    UnsupportedPythonVersionError,
    ValidationError,
    VibeError,
)


def _all_error_classes() -> list[type[VibeError]]:
    """Return every exported exception class in the module."""
    return [
        obj
        for name in exc_module.__all__
        if isinstance(obj := getattr(exc_module, name), type) and issubclass(obj, VibeError)
    ]


class TestHierarchyInvariants:
    def test_every_error_descends_from_vibe_error(self):
        assert _all_error_classes()
        for cls in _all_error_classes():
            assert issubclass(cls, Exception)

    def test_error_codes_are_unique(self):
        codes = [cls.code for cls in _all_error_classes()]
        assert len(codes) == len(set(codes)), "duplicate error codes break metrics and exit mapping"

    def test_every_error_has_a_non_empty_remediation(self):
        for cls in _all_error_classes():
            assert cls.default_remediation.strip(), f"{cls.__name__} lacks a remediation"


class TestVibeError:
    def test_str_includes_message_and_remediation(self):
        error = VibeError("it broke", remediation="turn it off and on")
        assert "it broke" in str(error)
        assert "turn it off and on" in str(error)

    def test_repr_includes_the_code(self):
        assert "vibe_error" in repr(VibeError("x"))

    def test_falls_back_to_class_level_remediation(self):
        assert VibeError("x").remediation == VibeError.default_remediation

    def test_to_dict_is_log_shaped(self):
        payload = VibeError("x", context={"path": "a.py"}).to_dict()
        assert payload["code"] == "vibe_error"
        assert payload["context"] == {"path": "a.py"}
        assert "cause" not in payload

    def test_to_dict_includes_cause_when_present(self):
        cause = ValueError("root cause")
        payload = VibeError("x", cause=cause).to_dict()
        assert payload["cause"] == "ValueError: root cause"

    def test_cause_populates_the_exception_chain(self):
        cause = ValueError("root")
        assert VibeError("x", cause=cause).__cause__ is cause

    def test_context_is_copied_not_aliased(self):
        original = {"a": 1}
        error = VibeError("x", context=original)
        original["a"] = 2
        assert error.context == {"a": 1}


class TestConfigurationErrors:
    def test_missing_configuration_suggests_the_env_var(self):
        error = MissingConfigurationError("model", searched=["env", "project"])
        assert isinstance(error, ConfigurationError)
        assert "VIBEWITHAI_MODEL" in error.remediation
        assert error.key == "model"

    def test_invalid_configuration_reports_the_received_type(self):
        error = InvalidConfigurationError("timeout", "abc", "must be a number")
        assert error.context["value_type"] == "str"
        assert "must be a number" in error.message

    def test_missing_credentials_names_the_login_command(self):
        error = MissingCredentialsError("openai")
        assert "vibewithai login --provider openai" in error.remediation
        assert error.context["env_var"] == "VIBEWITHAI_OPENAI_API_KEY"

    def test_missing_credentials_honours_a_custom_env_var(self):
        error = MissingCredentialsError("openai", env_var="OPENAI_API_KEY")
        assert "OPENAI_API_KEY" in error.remediation

    def test_invalid_credentials_records_the_status_code(self):
        error = InvalidCredentialsError("openai", status_code=401)
        assert error.context["status_code"] == 401
        assert error.provider == "openai"

    def test_unsupported_python_version_states_both_versions(self):
        error = UnsupportedPythonVersionError(running="3.9.1", required="3.11")
        assert "3.9.1" in error.message
        assert "3.11" in error.message


class TestValidationAndSafetyErrors:
    def test_validation_error_names_the_field(self):
        error = ValidationError("temperature", "must be <= 2.0", value=9.0)
        assert error.field == "temperature"
        assert error.context["value_type"] == "float"

    def test_confirmation_required_lists_targets_and_the_opt_in(self):
        error = ConfirmationRequiredError("fix", targets=["a.py", "b.py"])
        assert error.targets == ["a.py", "b.py"]
        assert "apply=True" in error.remediation
        assert "--yes" in error.remediation

    def test_file_access_error_carries_the_path(self):
        cause = PermissionError(13, "denied")
        error = FileAccessError("/tmp/x.py", "permission denied", cause=cause)
        assert error.path == "/tmp/x.py"
        assert error.__cause__ is cause


class TestProviderErrors:
    def test_provider_is_merged_into_context(self):
        error = ProviderError("boom", provider="openai", context={"status_code": 500})
        assert error.context == {"provider": "openai", "status_code": 500}

    def test_provider_not_found_lists_available_options(self):
        error = ProviderNotFoundError("gpt5", available=["openai", "anthropic"])
        assert "anthropic, openai" in error.remediation
        assert error.context["available"] == ["anthropic", "openai"]

    def test_timeout_reports_the_configured_limit(self):
        error = TimeoutError("openai", 30.0)
        assert "30.0s" in error.message
        assert error.context["timeout"] == 30.0

    def test_rate_limit_includes_retry_after_when_known(self):
        error = RateLimitError("openai", retry_after=12.0)
        assert "Retry after 12s" in error.message
        assert error.retry_after == 12.0

    def test_rate_limit_omits_retry_after_when_unknown(self):
        error = RateLimitError("openai")
        assert "Retry after" not in error.message
        assert error.retry_after is None

    def test_all_provider_errors_are_catchable_as_provider_error(self):
        for error in (
            NetworkError("x", provider="p"),
            TimeoutError("p", 1.0),
            RateLimitError("p"),
            ProviderNotFoundError("p"),
        ):
            with pytest.raises(ProviderError):
                raise error


class TestAnalysisErrors:
    def test_a_missing_builtin_backend_reads_as_a_broken_environment(self):
        # The backends ship with the package, so their absence is not a step
        # the user skipped — telling them to install an extra would send them
        # to a command that changes nothing.
        error = AnalyzerNotAvailableError("radon")
        assert "force-reinstall" in error.remediation
        assert "[analysis]" not in error.remediation
        assert error.analyzer == "radon"

    def test_a_plugin_analyzer_can_still_name_its_own_extra(self):
        assert "vibewithai[extras]" in AnalyzerNotAvailableError("x", extra="extras").remediation

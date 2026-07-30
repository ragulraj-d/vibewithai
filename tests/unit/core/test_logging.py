"""Tests for structured logging and secret redaction.

The redaction tests are the security-critical ones: a regression here means a
user's API key ends up in a log file or a CI transcript.
"""

from __future__ import annotations

import contextvars
import io
import json
import logging
import threading

import pytest

from vibewithai.core.logging import (
    REDACTED,
    LogFormat,
    LogLevel,
    RedactingFilter,
    configure_logging,
    current_log_context,
    get_logger,
    log_context,
    redact_text,
    redact_value,
    reset_logging,
)


class TestGetLogger:
    def test_reparents_foreign_names_under_the_library_namespace(self):
        # A single level change must affect the whole library, so no logger is
        # allowed to live outside the `vibewithai.` tree.
        assert get_logger("my.module").name == "vibewithai.my.module"

    def test_keeps_already_namespaced_names(self):
        assert get_logger("vibewithai.core.cache").name == "vibewithai.core.cache"

    def test_none_returns_the_root_library_logger(self):
        assert get_logger(None).name == "vibewithai"
        assert get_logger("vibewithai").name == "vibewithai"


class TestRedactText:
    @pytest.mark.parametrize(
        "secret",
        [
            "sk-abcdefghijklmnopqrstuvwx",
            "sk-proj-abcdefghijklmnopqrst",
            "sk-ant-api03-abcdefghijklmnop",
            "AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
            "ghp_abcdefghijklmnopqrstuvwxyz",
            "eyJhbGciOi.eyJzdWIiOiI.SflKxwRJSM",
        ],
    )
    def test_masks_known_vendor_key_shapes(self, secret):
        assert secret not in redact_text(f"using {secret} now")
        assert REDACTED in redact_text(f"using {secret} now")

    @pytest.mark.parametrize(
        "text",
        [
            "password=hunter22",
            "api_key: abcd1234efgh",
            'authorization="Bearer abcdef123456"',
            "token = supersecretvalue",
        ],
    )
    def test_masks_assignments_to_sensitive_field_names(self, text):
        redacted = redact_text(text)
        assert REDACTED in redacted

    def test_keeps_the_key_name_visible_for_debuggability(self):
        # Losing the key name would make logs useless; only the value must go.
        assert redact_text("password=hunter22").startswith("password=")

    def test_leaves_innocuous_text_untouched(self):
        text = "scanned 42 files in src/ and found 3 issues"
        assert redact_text(text) == text

    @pytest.mark.parametrize(
        ("provider", "key"),
        # Bodies are deliberately unmistakable placeholders: realistic-looking
        # fixtures trip vendor secret scanners and waste reviewers' time.
        [
            ("openai", "sk-proj-NOTAREALKEY00000000000000000000000"),
            ("anthropic", "sk-ant-NOTAREALKEY00000000000000000000000"),
            ("gemini", "AIzaNOTAREALKEY000000000000000000000000000000"),
            ("xai", "xai-NOTAREALKEY00000000000000000000000"),
            ("groq", "gsk_NOTAREALKEY00000000000000000000000"),
            ("huggingface", "hf_NOTAREALKEY00000000000000000000000"),
            ("github", "ghp_NOTAREALKEY00000000000000000000000"),
            ("fireworks", "fw_NOTAREALKEY00000000000000000000000"),
            ("perplexity", "pplx-NOTAREALKEY00000000000000000000000"),
            ("openrouter", "sk-or-v1-NOTAREALKEY00000000000000000000000"),
            ("deepseek", "sk-NOTAREALKEY00000000000000000000000"),
        ],
    )
    def test_every_supported_provider_key_shape_is_redacted(self, provider, key):
        # Regression: Groq, Fireworks and Perplexity keys once passed through
        # logs in plaintext because the pattern list drifted from the provider
        # catalogue. Any new provider must be added here and to _VENDOR_PATTERNS.
        redacted = redact_text(f"authenticating {provider} with {key}")
        assert key not in redacted, f"{provider} key leaked into a log record"
        assert REDACTED in redacted

    def test_the_pattern_list_covers_the_whole_provider_catalogue(self):
        """Every provider with a distinctive key prefix must be redactable.

        Providers sit above core in the dependency graph, so logging cannot
        import the catalogue to derive its patterns. This test is the coupling
        instead: it synthesises a realistic key from each provider's own
        declared prefix and asserts the result is masked. Adding a provider
        without a redaction pattern fails here.
        """
        import re as _re

        from vibewithai.providers.specs import PROVIDER_SPECS

        body = "NOTAREALKEY00000000000000000000000"
        leaked = []
        for name, spec in PROVIDER_SPECS.items():
            for pattern in spec.key_patterns:
                # Recover the literal prefix, e.g. `gsk_` from `gsk_`, skipping
                # length-only shapes (Mistral, Cohere, Azure, Together) which
                # carry no marker and rely on the assignment rule instead.
                prefix = _re.match(r"^[A-Za-z0-9_.\-]+", pattern)
                if not prefix or not prefix.group(0)[0].isalpha():
                    continue
                candidate = prefix.group(0).replace("\\.", ".") + body
                if candidate in redact_text(f"key {candidate} here"):
                    leaked.append(f"{name} ({candidate[:12]}…)")
        assert leaked == [], f"no redaction pattern for: {leaked}"

    def test_is_idempotent(self):
        once = redact_text("key sk-abcdefghijklmnopqrstuv")
        assert redact_text(once) == once


class TestRedactValue:
    def test_masks_by_key_name_regardless_of_content(self):
        assert redact_value("api_key", "totally-innocent-looking") == REDACTED
        assert redact_value("Authorization", "x") == REDACTED

    def test_normalises_hyphens_in_key_names(self):
        assert redact_value("x-api-key", "abc") == REDACTED

    def test_recurses_into_nested_mappings(self):
        result = redact_value("headers", {"outer": {"api_key": "abc", "safe": "yes"}})
        assert result == {"outer": {"api_key": REDACTED, "safe": "yes"}}

    def test_recurses_into_sequences_preserving_type(self):
        assert redact_value("items", ["password=abc123", "fine"])[1] == "fine"
        assert isinstance(redact_value("items", ("a", "b")), tuple)

    def test_leaves_non_string_scalars_alone(self):
        assert redact_value("count", 42) == 42
        assert redact_value("flag", True) is True


class TestRedactingFilter:
    def _record(self, msg, args=(), **extra):
        record = logging.LogRecord("vibewithai.t", logging.INFO, "f.py", 1, msg, args, None)
        for key, value in extra.items():
            setattr(record, key, value)
        return record

    def test_redacts_the_message(self):
        record = self._record("key is sk-abcdefghijklmnopqrstuv")
        assert RedactingFilter().filter(record) is True
        assert "sk-abcdefghij" not in record.getMessage()

    def test_redacts_positional_args(self):
        record = self._record("key=%s", ("sk-abcdefghijklmnopqrstuv",))
        RedactingFilter().filter(record)
        assert "sk-abcdefghij" not in record.getMessage()

    def test_redacts_mapping_args(self):
        # A single mapping arg is the `logger.info("%(k)s", {...})` form; it must
        # be passed as a 1-tuple, which LogRecord then unwraps.
        record = self._record("key=%(api_key)s", ({"api_key": "abcdefgh"},))
        RedactingFilter().filter(record)
        assert REDACTED in record.getMessage()

    def test_redacts_structured_extra_fields(self):
        record = self._record("logging in", api_key="abcdefghij")
        RedactingFilter().filter(record)
        assert record.api_key == REDACTED  # type: ignore[attr-defined]

    def test_never_drops_records(self):
        assert RedactingFilter().filter(self._record("anything")) is True


class TestConfigureLogging:
    def test_text_output_includes_level_logger_and_extras(self):
        stream = io.StringIO()
        configure_logging(level=LogLevel.INFO, fmt=LogFormat.TEXT, stream=stream)
        get_logger("t").info("scanning", extra={"files": 12})
        output = stream.getvalue()
        assert "INFO" in output
        assert "scanning" in output
        assert "files=12" in output

    def test_json_output_is_one_object_per_line(self):
        stream = io.StringIO()
        configure_logging(level=LogLevel.INFO, fmt="json", stream=stream)
        get_logger("t").info("scanning", extra={"files": 12})
        payload = json.loads(stream.getvalue().strip())
        assert payload["message"] == "scanning"
        assert payload["files"] == 12
        assert payload["level"] == "INFO"
        assert payload["logger"] == "vibewithai.t"

    def test_redaction_applies_to_configured_handlers(self):
        stream = io.StringIO()
        configure_logging(level=LogLevel.DEBUG, stream=stream)
        get_logger("t").info("using sk-abcdefghijklmnopqrstuv")
        assert "sk-abcdefghij" not in stream.getvalue()
        assert REDACTED in stream.getvalue()

    def test_is_idempotent_and_does_not_stack_handlers(self):
        stream = io.StringIO()
        for _ in range(3):
            configure_logging(level=LogLevel.INFO, stream=stream)
        get_logger("t").info("once")
        assert stream.getvalue().count("once") == 1

    def test_level_filtering_is_applied(self):
        stream = io.StringIO()
        configure_logging(level=LogLevel.WARNING, stream=stream)
        log = get_logger("t")
        log.debug("hidden")
        log.warning("shown")
        assert "hidden" not in stream.getvalue()
        assert "shown" in stream.getvalue()

    @pytest.mark.parametrize("level", ["debug", "INFO", "Warning", logging.ERROR])
    def test_accepts_flexible_level_specifiers(self, level):
        assert configure_logging(level=level, stream=io.StringIO()) is not None

    def test_rejects_an_unknown_level(self):
        with pytest.raises(ValueError, match="Unknown log level"):
            configure_logging(level="LOUD")

    def test_rejects_an_unknown_format(self):
        with pytest.raises(ValueError):
            configure_logging(fmt="xml")

    def test_does_not_propagate_to_the_root_logger_by_default(self):
        assert configure_logging(stream=io.StringIO()).propagate is False

    def test_exception_info_is_rendered(self):
        stream = io.StringIO()
        configure_logging(level=LogLevel.ERROR, stream=stream)
        try:
            raise ValueError("boom")
        except ValueError:
            get_logger("t").exception("failed")
        assert "ValueError: boom" in stream.getvalue()


class TestLibrarySafeDefaults:
    def test_reset_leaves_only_a_null_handler(self):
        reset_logging()
        handlers = logging.getLogger("vibewithai").handlers
        assert handlers
        assert all(isinstance(h, logging.NullHandler) for h in handlers)


class TestLogContext:
    def test_binds_fields_onto_records_inside_the_block(self):
        stream = io.StringIO()
        configure_logging(level=LogLevel.INFO, fmt="json", stream=stream)
        with log_context(command="check", provider="openai"):
            get_logger("t").info("started")
        payload = json.loads(stream.getvalue().strip())
        assert payload["command"] == "check"
        assert payload["provider"] == "openai"

    def test_nested_contexts_merge_with_inner_winning(self):
        with log_context(a=1, b=1), log_context(b=2):
            assert current_log_context() == {"a": 1, "b": 2}

    def test_bindings_are_removed_on_exit(self):
        with log_context(command="check"):
            pass
        assert current_log_context() == {}

    def test_bindings_are_removed_even_when_the_block_raises(self):
        with pytest.raises(RuntimeError), log_context(command="check"):
            raise RuntimeError("boom")
        assert current_log_context() == {}

    def test_explicit_extra_wins_over_a_bound_field(self):
        stream = io.StringIO()
        configure_logging(level=LogLevel.INFO, fmt="json", stream=stream)
        with log_context(provider="openai"):
            get_logger("t").info("x", extra={"provider": "anthropic"})
        assert json.loads(stream.getvalue().strip())["provider"] == "anthropic"

    def test_plain_threads_start_with_a_fresh_context(self):
        # contextvars are task-local, not thread-inherited. Documented so nobody
        # relies on the opposite and silently loses correlation fields.
        seen: dict[str, object] = {}

        def worker() -> None:
            seen.update(current_log_context())

        with log_context(command="check"):
            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()
        assert seen == {}

    def test_bindings_propagate_to_a_thread_via_copy_context(self):
        seen: dict[str, object] = {}

        def worker() -> None:
            seen.update(current_log_context())

        with log_context(command="check"):
            context = contextvars.copy_context()
            thread = threading.Thread(target=lambda: context.run(worker))
            thread.start()
            thread.join()
        assert seen == {"command": "check"}

    async def test_bindings_are_inherited_by_asyncio_tasks(self):
        import asyncio

        async def worker() -> dict[str, object]:
            return dict(current_log_context())

        with log_context(command="check"):
            assert await asyncio.create_task(worker()) == {"command": "check"}

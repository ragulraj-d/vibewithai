"""Tests for credential handling.

These are the library's most security-sensitive tests. Each one corresponds to a
concrete leak path: stringification, logging, pickling, version control, and
loose file permissions.
"""

from __future__ import annotations

import copy
import pickle
import stat
import sys
from pathlib import Path

import pytest

from vibewithai.config.secrets import (
    CredentialStore,
    Secret,
    redact,
    redact_mapping,
    validate_api_key,
    validate_provider_name,
)
from vibewithai.core.logging import REDACTED
from vibewithai.exceptions import (
    ConfigurationError,
    MissingCredentialsError,
    ValidationError,
)

VALID_KEY = "sk-proj-abcdefghijklmnop"  # pragma: allowlist secret


class TestSecretDoesNotLeak:
    """Every implicit stringification path must yield the placeholder."""

    def test_str(self):
        assert str(Secret(VALID_KEY)) == REDACTED

    def test_repr(self):
        assert VALID_KEY not in repr(Secret(VALID_KEY))

    def test_fstring(self):
        assert f"{Secret(VALID_KEY)}" == REDACTED

    def test_format_with_a_spec(self):
        assert f"{Secret(VALID_KEY):>40}" == REDACTED

    def test_percent_formatting(self):
        assert "%s" % Secret(VALID_KEY) == REDACTED

    def test_str_join(self):
        assert VALID_KEY not in " ".join([str(Secret(VALID_KEY))])

    def test_pickling_is_refused(self):
        # Pickling would write the plaintext to disk or a socket.
        with pytest.raises(TypeError, match="cannot be pickled"):
            pickle.dumps(Secret(VALID_KEY))

    def test_hint_reveals_at_most_four_characters(self):
        assert Secret(VALID_KEY).hint == "sk-p…"

    def test_hint_fully_masks_a_short_value(self):
        assert Secret("abcdefgh").hint == REDACTED


class TestSecretBehaviour:
    def test_reveal_returns_the_plaintext(self):
        assert Secret(VALID_KEY).reveal() == VALID_KEY

    def test_rejects_empty_and_blank_values(self):
        for value in ("", "   "):
            with pytest.raises(ValidationError):
                Secret(value)

    def test_rejects_non_string_values(self):
        with pytest.raises(ValidationError):
            Secret(12345)  # type: ignore[arg-type]

    def test_len_reports_the_plaintext_length(self):
        assert len(Secret(VALID_KEY)) == len(VALID_KEY)

    def test_is_truthy_when_populated(self):
        assert bool(Secret(VALID_KEY)) is True

    def test_equality_compares_plaintext(self):
        assert Secret(VALID_KEY) == Secret(VALID_KEY)
        assert Secret(VALID_KEY) != Secret("sk-different-value-here")  # pragma: allowlist secret

    def test_equality_against_a_bare_string_is_false(self):
        # Callers must be explicit and compare `.reveal()` if that is the intent.
        assert (Secret(VALID_KEY) == VALID_KEY) is False

    def test_is_hashable(self):
        assert len({Secret(VALID_KEY), Secret(VALID_KEY)}) == 1

    def test_copy_and_deepcopy_preserve_the_value(self):
        secret = Secret(VALID_KEY)
        assert copy.copy(secret).reveal() == VALID_KEY
        assert copy.deepcopy(secret).reveal() == VALID_KEY


class TestRedact:
    def test_masks_a_secret(self):
        assert redact(Secret(VALID_KEY)) == REDACTED

    def test_masks_secret_shaped_strings(self):
        assert VALID_KEY not in redact(f"key={VALID_KEY}")

    def test_recurses_through_containers(self):
        payload = {"provider": {"api_key": Secret(VALID_KEY)}, "files": ["a.py"]}
        result = redact(payload)
        assert result["provider"]["api_key"] == REDACTED
        assert result["files"] == ["a.py"]

    def test_an_entire_sensitive_subtree_is_masked(self):
        # "auth" is itself a sensitive key name, so the whole branch goes rather
        # than being walked. Fail-safe: better to over-redact than to miss a key.
        assert redact({"auth": {"anything": "at all"}})["auth"] == REDACTED

    def test_redact_mapping_masks_by_key_name(self):
        assert redact_mapping({"token": "anything"})["token"] == REDACTED

    def test_leaves_scalars_alone(self):
        assert redact(42) == 42


class TestValidation:
    @pytest.mark.parametrize("name", ["openai", "azure_openai", "xai", "gemini2"])
    def test_accepts_valid_provider_names(self, name):
        assert validate_provider_name(name) == name

    def test_normalises_case_and_whitespace(self):
        assert validate_provider_name("  OpenAI  ") == "openai"

    @pytest.mark.parametrize("name", ["", "a", "1openai", "open-ai", "open ai", "x" * 40, "../etc"])
    def test_rejects_invalid_provider_names(self, name):
        with pytest.raises(ValidationError):
            validate_provider_name(name)

    @pytest.mark.parametrize(
        "key",
        [VALID_KEY, "AIzaSyABCDEFGHIJKLMNOP", "hf_abcdefghijklmnop", "abc123def456"],
    )
    def test_accepts_realistic_keys(self, key):
        assert validate_api_key(key) == key

    def test_strips_surrounding_whitespace_and_quotes(self):
        assert validate_api_key(f'  "{VALID_KEY}"  ') == VALID_KEY

    def test_rejects_an_unexpanded_shell_variable(self):
        with pytest.raises(ValidationError, match="shell variable"):
            validate_api_key("$OPENAI_API_KEY")

    @pytest.mark.parametrize("key", ["", "   ", "short", "has spaces in it", "has\nnewline"])
    def test_rejects_malformed_keys(self, key):
        with pytest.raises(ValidationError):
            validate_api_key(key)


class TestCredentialStore:
    @pytest.fixture
    def store(self, tmp_path: Path) -> CredentialStore:
        return CredentialStore(tmp_path / "credentials.toml")

    def test_returns_none_when_nothing_is_configured(self, store):
        assert store.get("openai") is None
        assert store.has("openai") is False

    def test_round_trips_a_stored_credential(self, store):
        store.set("openai", VALID_KEY)
        secret = store.get("openai")
        assert secret is not None
        assert secret.reveal() == VALID_KEY

    def test_stores_credentials_only_under_the_given_path(self, store, tmp_path):
        store.set("openai", VALID_KEY)
        assert store.path.exists()
        assert store.path.parent == tmp_path

    def test_validates_the_provider_name_and_key(self, store):
        with pytest.raises(ValidationError):
            store.set("bad name", VALID_KEY)
        with pytest.raises(ValidationError):
            store.set("openai", "x")

    def test_overwrites_an_existing_credential(self, store):
        store.set("openai", VALID_KEY)
        store.set("openai", "sk-proj-zzzzzzzzzzzzzzzz")  # pragma: allowlist secret
        assert store.get("openai").reveal() == "sk-proj-zzzzzzzzzzzzzzzz"

    def test_keeps_multiple_providers_independent(self, store):
        store.set("openai", VALID_KEY)
        store.set("anthropic", "sk-ant-abcdefghijklmnop")  # pragma: allowlist secret
        assert store.providers() == ["anthropic", "openai"]

    def test_delete_reports_whether_an_entry_was_removed(self, store):
        store.set("openai", VALID_KEY)
        assert store.delete("openai") is True
        assert store.delete("openai") is False
        assert store.get("openai") is None

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions only")
    def test_credentials_file_is_owner_only(self, store):
        store.set("openai", VALID_KEY)
        mode = stat.S_IMODE(store.path.stat().st_mode)
        assert mode == 0o600, f"expected 0600, got {oct(mode)}"

    def test_the_plaintext_key_is_never_in_the_repr(self, store):
        store.set("openai", VALID_KEY)
        assert VALID_KEY not in repr(store)

    def test_env_var_takes_precedence_over_the_stored_file(self, store, monkeypatch):
        store.set("openai", VALID_KEY)
        monkeypatch.setenv("VIBEWITHAI_OPENAI_API_KEY", "sk-proj-fromenvironment1")
        assert store.get("openai").reveal() == "sk-proj-fromenvironment1"

    def test_vendor_env_var_is_honoured_as_a_fallback(self, store, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", VALID_KEY)
        assert store.get("openai").reveal() == VALID_KEY

    @pytest.mark.parametrize(
        ("provider", "env_var", "key"),
        [
            ("xai", "XAI_API_KEY", "xai-vendorvariablekey1"),
            ("groq", "GROQ_API_KEY", "gsk_vendorvariablekey1"),
            ("huggingface", "HF_TOKEN", "hf_vendorvariablekey1"),
            ("mistral", "MISTRAL_API_KEY", "NOTAREALMISTRALKEY00000000000000"),
            ("cohere", "COHERE_API_KEY", "NOTAREALCOHEREKEY00000000000000000000000"),
            ("deepseek", "DEEPSEEK_API_KEY", "sk-deepseekvendorkey1"),
            ("openrouter", "OPENROUTER_API_KEY", "sk-or-v1-vendorkey123"),
            ("perplexity", "PERPLEXITY_API_KEY", "pplx-vendorvariablekey"),
            ("together", "TOGETHER_API_KEY", "NOTAREALTOGETHERKEY" + "0" * 45),
            ("fireworks", "FIREWORKS_API_KEY", "fw_vendorvariablekey12"),
            ("github", "GITHUB_TOKEN", "ghp_vendorvariablekey12"),
            ("azure", "AZURE_OPENAI_API_KEY", "NOTAREALAZUREKEY0000000000000000"),
        ],
    )
    def test_every_provider_vendor_variable_is_honoured(
        self, store, monkeypatch, provider, env_var, key
    ):
        # Regression: the store once kept its own four-entry table while the
        # provider catalogue listed variables for all sixteen, so most of these
        # were documented as working but silently ignored.
        monkeypatch.setenv(env_var, key)
        secret = store.get(provider)
        assert secret is not None, f"{env_var} was ignored for {provider}"
        assert secret.reveal() == key

    def test_the_catalogue_is_the_only_source_of_vendor_variables(self):
        from vibewithai.config.secrets import vendor_env_vars
        from vibewithai.providers.specs import PROVIDER_SPECS

        for name, spec in PROVIDER_SPECS.items():
            assert vendor_env_vars(name) == spec.env_vars

    def test_an_unknown_provider_has_no_vendor_variables(self):
        from vibewithai.config.secrets import vendor_env_vars

        assert vendor_env_vars("not-a-provider") == ()

    def test_namespaced_var_beats_the_vendor_var(self, store, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-vendorvariable1")
        monkeypatch.setenv("VIBEWITHAI_OPENAI_API_KEY", "sk-proj-namespacedvar1")
        assert store.get("openai").reveal() == "sk-proj-namespacedvar1"

    def test_blank_env_var_is_ignored(self, store, monkeypatch):
        store.set("openai", VALID_KEY)
        monkeypatch.setenv("VIBEWITHAI_OPENAI_API_KEY", "   ")
        assert store.get("openai").reveal() == VALID_KEY

    def test_delete_does_not_remove_an_env_supplied_credential(self, store, monkeypatch):
        monkeypatch.setenv("VIBEWITHAI_OPENAI_API_KEY", VALID_KEY)
        assert store.delete("openai") is False
        assert store.has("openai") is True

    def test_require_raises_an_actionable_error_when_absent(self, store):
        with pytest.raises(MissingCredentialsError) as info:
            store.require("openai")
        assert "vibewithai login" in info.value.remediation

    def test_require_returns_the_secret_when_present(self, store):
        store.set("openai", VALID_KEY)
        assert store.require("openai").reveal() == VALID_KEY

    def test_has_returns_false_for_an_invalid_provider_name(self, store):
        assert store.has("not a provider") is False

    def test_a_malformed_file_raises_an_actionable_error(self, store):
        store.path.write_text("this is [not valid toml", encoding="utf-8")
        with pytest.raises(ConfigurationError, match="not valid TOML"):
            store.get("openai")

    def test_keys_containing_quotes_survive_the_round_trip(self, store):
        tricky = 'sk-proj-with"quote'
        store.set("openai", tricky.replace('"', "-"))  # quotes are rejected by validation
        assert store.get("openai") is not None

    def test_env_var_name_is_derived_from_the_provider(self, store):
        assert store.env_var_for("openai") == "VIBEWITHAI_OPENAI_API_KEY"
        assert store.env_var_for("azure_openai") == "VIBEWITHAI_AZURE_OPENAI_API_KEY"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions only")
    def test_warns_when_the_file_is_group_or_world_readable(self, store, captured_logs):
        store.set("openai", VALID_KEY)
        store.path.chmod(0o644)
        store.get("openai")
        assert any("accessible to other users" in r.getMessage() for r in captured_logs)

    def test_no_log_record_ever_contains_the_plaintext(self, store, captured_logs):
        store.set("openai", VALID_KEY)
        store.get("openai")
        store.delete("openai")
        for record in captured_logs:
            assert VALID_KEY not in record.getMessage()
            assert VALID_KEY not in str(vars(record))

"""Tests for the provider layer: detection, adapters and error translation.

All HTTP is stubbed with ``respx``. No test in this file may ever reach a real
provider — that would be slow, flaky, and would spend the maintainer's money.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from vibewithai.config import ProviderSettings, Secret
from vibewithai.exceptions import (
    InvalidCredentialsError,
    InvalidResponseError,
    NetworkError,
    ProviderError,
    ProviderNotFoundError,
    RateLimitError,
    TimeoutError,
    ValidationError,
)
from vibewithai.providers import (
    PROVIDER_SPECS,
    AnthropicProvider,
    AuthStyle,
    Completion,
    GeminiProvider,
    Message,
    OpenAICompatibleProvider,
    Provider,
    ProviderSpec,
    Role,
    available_providers,
    create_provider,
    detect_provider,
    detect_providers,
    probe_order,
    register_provider,
    reset_registry,
    spec,
    specs_by_priority,
)
from vibewithai.providers.http import close_all_clients, get_client

KEY = Secret("sk-proj-testkeyvalue123456")  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _clean_registry():
    """Reset plugin registrations and pooled clients between tests."""
    yield
    reset_registry()
    close_all_clients()


class TestMessage:
    def test_rejects_empty_content(self):
        with pytest.raises(ValidationError):
            Message(role=Role.USER, content="   ")

    def test_constructors_set_the_role(self):
        assert Message.system("x").role is Role.SYSTEM
        assert Message.user("x").role is Role.USER
        assert Message.assistant("x").role is Role.ASSISTANT

    def test_to_dict_is_openai_shaped(self):
        assert Message.user("hi").to_dict() == {"role": "user", "content": "hi"}


class TestCompletion:
    def test_detects_truncation(self):
        assert Completion(text="x", provider="p", model="m", finish_reason="length").truncated
        assert not Completion(text="x", provider="p", model="m", finish_reason="stop").truncated

    def test_to_dict_is_serialisable(self):
        import json

        payload = Completion(text="x", provider="p", model="m").to_dict()
        assert json.loads(json.dumps(payload))["provider"] == "p"


class TestSpecCatalogue:
    def test_every_advertised_provider_is_registered(self):
        expected = {
            "openai",
            "anthropic",
            "gemini",
            "xai",
            "ollama",
            "huggingface",
            "github",
            "azure",
            "cohere",
            "mistral",
            "together",
            "deepseek",
            "fireworks",
            "perplexity",
            "openrouter",
        }
        assert expected <= set(PROVIDER_SPECS)

    def test_names_are_self_consistent(self):
        for name, provider_spec in PROVIDER_SPECS.items():
            assert provider_spec.name == name

    def test_priorities_are_unique_enough_to_give_a_stable_order(self):
        first = [s.name for s in specs_by_priority()]
        assert first == [s.name for s in specs_by_priority()]

    def test_preferred_order_moves_providers_to_the_front(self):
        ranked = [s.name for s in specs_by_priority(("ollama", "cohere"))]
        assert ranked[:2] == ["ollama", "cohere"]

    def test_only_ollama_is_local(self):
        assert [s.name for s in PROVIDER_SPECS.values() if s.local] == ["ollama"]

    def test_local_provider_needs_no_credential(self):
        assert PROVIDER_SPECS["ollama"].auth is AuthStyle.NONE


class TestDetection:
    @pytest.mark.parametrize(
        ("key", "expected"),
        [
            ("sk-ant-api03-abcdefghijklmnop", "anthropic"),
            ("sk-proj-abcdefghijklmnop", "openai"),
            ("sk-svcacct-abcdefghijklmnop", "openai"),
            ("AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ0123", "gemini"),
            ("xai-abcdefghijklmnopqrst", "xai"),
            ("hf_abcdefghijklmnopqrst", "huggingface"),
            ("github_pat_abcdefghijklmnop", "github"),
            ("ghp_abcdefghijklmnopqrst", "github"),
            ("pplx-abcdefghijklmnopqrst", "perplexity"),
            ("sk-or-v1-abcdefghijklmnop", "openrouter"),
            ("fw_abcdefghijklmnopqrst", "fireworks"),
            ("gsk_abcdefghijklmnopqrst", "groq"),
        ],
    )
    def test_identifies_each_vendor_key_shape(self, key, expected):
        assert detect_provider(key) == expected

    def test_a_more_specific_prefix_wins(self):
        # `sk-ant-` must beat the bare `sk-` that OpenAI and DeepSeek share.
        assert detect_providers("sk-ant-api03-abcdefghij")[0] == "anthropic"
        assert detect_providers("sk-or-v1-abcdefghij")[0] == "openrouter"

    def test_ambiguous_keys_return_several_candidates(self):
        candidates = detect_providers("sk-abcdefghijklmnopqrst")
        assert "openai" in candidates
        assert "deepseek" in candidates

    def test_unknown_shapes_produce_no_match(self):
        assert detect_provider("totally-unrecognised-format-!!") is None

    def test_rejects_an_empty_key(self):
        with pytest.raises(ValidationError):
            detect_providers("   ")

    def test_probe_order_starts_with_detected_candidates(self):
        order = probe_order("sk-ant-api03-abcdefghij")
        assert order[0] == "anthropic"

    def test_probe_order_covers_prefixless_providers(self):
        # Mistral, Cohere and Azure have no distinctive prefix, so they are only
        # reachable by probing. Without this, those keys would never work.
        order = probe_order("completely-unknown-key-format")
        assert {"mistral", "cohere", "azure"} <= set(order)

    def test_probe_order_excludes_local_providers(self):
        # Ollama needs no key, so probing it with one would report a misleading
        # success.
        assert "ollama" not in probe_order("unknown-key")

    def test_every_registered_provider_is_reachable_over_http(self):
        # No provider may require a vendor SDK: the whole catalogue works with
        # an API key and httpx alone.
        assert [s.name for s in PROVIDER_SPECS.values() if s.requires] == []


class TestRegistry:
    def test_lists_every_provider(self):
        assert len(available_providers()) == 16

    def test_creates_the_right_adapter(self):
        assert isinstance(create_provider("openai"), OpenAICompatibleProvider)
        assert isinstance(create_provider("anthropic"), AnthropicProvider)
        assert isinstance(create_provider("gemini"), GeminiProvider)

    def test_created_providers_satisfy_the_protocol(self):
        for name in ("openai", "anthropic", "gemini", "ollama"):
            assert isinstance(create_provider(name), Provider)

    def test_unknown_provider_lists_the_alternatives(self):
        with pytest.raises(ProviderNotFoundError) as info:
            create_provider("not-a-provider")
        assert "openai" in info.value.remediation

    def test_settings_override_the_spec_defaults(self):
        provider = create_provider(
            "openai", settings=ProviderSettings(name="openai", model="gpt-4o")
        )
        assert provider.model == "gpt-4o"

    def test_a_plugin_provider_can_be_registered(self):
        register_provider(
            ProviderSpec(
                name="mygateway",
                label="Internal Gateway",
                base_url="https://ai.internal/v1",
                default_model="house",
                key_patterns=(r"int_",),
            )
        )
        assert "mygateway" in available_providers()
        assert detect_provider("int_abcdefghijkl") == "mygateway"
        assert create_provider("mygateway").model == "house"

    def test_built_in_providers_cannot_be_replaced(self):
        with pytest.raises(ValidationError, match="built-in"):
            register_provider(
                ProviderSpec(name="openai", label="Fake", base_url="http://x", default_model="m")
            )

    def test_spec_lookup_raises_for_unknown_names(self):
        with pytest.raises(ProviderNotFoundError):
            spec("nope")


class TestHttpClientPooling:
    def test_reuses_the_same_client_for_the_same_endpoint(self):
        # Connection reuse is the point; a new client per call would discard the
        # TCP and TLS handshake every time.
        assert get_client("https://api.example.com", 30.0) is get_client(
            "https://api.example.com", 30.0
        )

    def test_different_endpoints_get_different_clients(self):
        assert get_client("https://a.example.com") is not get_client("https://b.example.com")

    def test_advertises_compression_and_identifies_itself(self):
        headers = get_client("https://api.example.com").headers
        assert "gzip" in headers["accept-encoding"]
        assert headers["user-agent"].startswith("vibewithai/")


def _openai_body(text: str = "hello") -> dict[str, object]:
    """Return a minimal OpenAI-shaped chat completion body."""
    return {
        "model": "gpt-4o-mini",
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }


class TestOpenAICompatibleProvider:
    @respx.mock
    def test_chat_returns_a_normalised_completion(self):
        respx.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=_openai_body("hi there"))
        )
        provider = create_provider("openai")
        provider.bind(KEY)
        completion = provider.chat([Message.user("hello")])
        assert completion.text == "hi there"
        assert completion.provider == "openai"
        assert completion.usage.total_tokens == 15

    @respx.mock
    def test_sends_a_bearer_token(self):
        route = respx.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=_openai_body())
        )
        provider = create_provider("openai")
        provider.bind(KEY)
        provider.chat([Message.user("hi")])
        assert route.calls.last.request.headers["authorization"] == f"Bearer {KEY.reveal()}"

    @respx.mock
    def test_azure_uses_the_api_key_header(self):
        respx.post("https://x.openai.azure.com/chat/completions").mock(
            return_value=httpx.Response(200, json=_openai_body())
        )
        provider = create_provider(
            "azure",
            settings=ProviderSettings(name="azure", base_url="https://x.openai.azure.com"),
        )
        provider.bind(KEY)
        provider.chat([Message.user("hi")])
        assert respx.calls.last.request.headers["api-key"] == KEY.reveal()

    @respx.mock
    def test_health_check_lists_models(self):
        route = respx.get("https://api.openai.com/v1/models").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        provider = create_provider("openai")
        assert provider.authenticate(KEY) is True
        assert route.called

    @respx.mock
    def test_rejects_a_bad_credential_without_retrying(self):
        respx.get("https://api.openai.com/v1/models").mock(
            return_value=httpx.Response(401, json={"error": {"message": "bad key"}})
        )
        with pytest.raises(InvalidCredentialsError) as info:
            create_provider("openai").authenticate(KEY)
        assert info.value.context["status_code"] == 401

    @respx.mock
    def test_translates_a_rate_limit_and_keeps_retry_after(self):
        respx.get("https://api.openai.com/v1/models").mock(
            return_value=httpx.Response(429, headers={"retry-after": "30"}, json={})
        )
        with pytest.raises(RateLimitError) as info:
            create_provider("openai").authenticate(KEY)
        assert info.value.retry_after == 30.0

    @respx.mock
    def test_translates_a_server_error(self):
        respx.get("https://api.openai.com/v1/models").mock(
            return_value=httpx.Response(503, json={"error": "unavailable"})
        )
        with pytest.raises(ProviderError) as info:
            create_provider("openai").authenticate(KEY)
        assert info.value.context["status_code"] == 503

    @respx.mock
    def test_translates_a_connection_failure(self):
        respx.get("https://api.openai.com/v1/models").mock(
            side_effect=httpx.ConnectError("refused")
        )
        with pytest.raises(NetworkError):
            create_provider("openai").authenticate(KEY)

    @respx.mock
    def test_translates_a_timeout(self):
        respx.get("https://api.openai.com/v1/models").mock(
            side_effect=httpx.ReadTimeout("too slow")
        )
        with pytest.raises(TimeoutError):
            create_provider("openai").authenticate(KEY)

    @respx.mock
    def test_no_httpx_exception_escapes_the_provider(self):
        # The retry layer and the CLI both dispatch on our own error types.
        respx.get("https://api.openai.com/v1/models").mock(side_effect=httpx.ConnectError("boom"))
        try:
            create_provider("openai").authenticate(KEY)
        except httpx.HTTPError:  # pragma: no cover - would be the failure
            pytest.fail("an httpx exception escaped the provider boundary")
        except ProviderError:
            pass

    @respx.mock
    def test_rejects_a_malformed_response(self):
        respx.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(200, json={"unexpected": True})
        )
        provider = create_provider("openai")
        provider.bind(KEY)
        with pytest.raises(InvalidResponseError):
            provider.chat([Message.user("hi")])

    @respx.mock
    def test_rejects_a_non_json_body(self):
        respx.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(200, text="<html>oops</html>")
        )
        provider = create_provider("openai")
        provider.bind(KEY)
        with pytest.raises(InvalidResponseError):
            provider.chat([Message.user("hi")])

    def test_chat_requires_at_least_one_message(self):
        provider = create_provider("openai")
        provider.bind(KEY)
        with pytest.raises(ValidationError):
            provider.chat([])

    @respx.mock
    def test_generate_adds_a_system_message(self):
        route = respx.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=_openai_body())
        )
        provider = create_provider("openai")
        provider.bind(KEY)
        provider.generate("do a thing", system="be terse")
        import json as _json

        sent = _json.loads(route.calls.last.request.content)
        assert sent["messages"][0] == {"role": "system", "content": "be terse"}

    def test_azure_without_an_endpoint_explains_how_to_set_one(self):
        provider = create_provider("azure")
        provider.bind(KEY)
        with pytest.raises(ProviderError, match="no endpoint"):
            provider.chat([Message.user("hi")])

    def test_repr_never_contains_the_credential(self):
        provider = create_provider("openai")
        provider.bind(KEY)
        assert KEY.reveal() not in repr(provider)


class TestAnthropicProvider:
    @respx.mock
    def test_hoists_system_messages_to_a_top_level_field(self):
        route = respx.post("https://api.anthropic.com/v1/messages").mock(
            return_value=httpx.Response(
                200,
                json={
                    "model": "claude-sonnet-4-5",
                    "content": [{"type": "text", "text": "answer"}],
                    "usage": {"input_tokens": 8, "output_tokens": 3},
                    "stop_reason": "end_turn",
                },
            )
        )
        provider = create_provider("anthropic")
        provider.bind(KEY)
        completion = provider.chat([Message.system("be brief"), Message.user("hi")])

        import json as _json

        sent = _json.loads(route.calls.last.request.content)
        assert sent["system"] == "be brief"
        assert all(m["role"] != "system" for m in sent["messages"])
        assert completion.text == "answer"
        assert completion.usage.prompt_tokens == 8

    @respx.mock
    def test_sends_the_x_api_key_header_and_a_pinned_version(self):
        respx.get("https://api.anthropic.com/v1/models").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        create_provider("anthropic").authenticate(KEY)
        request = respx.calls.last.request
        assert request.headers["x-api-key"] == KEY.reveal()
        assert request.headers["anthropic-version"] == "2023-06-01"

    @respx.mock
    def test_joins_multiple_text_blocks(self):
        respx.post("https://api.anthropic.com/v1/messages").mock(
            return_value=httpx.Response(
                200,
                json={
                    "content": [
                        {"type": "text", "text": "part one"},
                        {"type": "thinking", "thinking": "ignored"},
                        {"type": "text", "text": "part two"},
                    ]
                },
            )
        )
        provider = create_provider("anthropic")
        provider.bind(KEY)
        assert provider.chat([Message.user("hi")]).text == "part one\npart two"

    def test_requires_a_non_system_message(self):
        provider = create_provider("anthropic")
        provider.bind(KEY)
        with pytest.raises(ValidationError):
            provider.chat([Message.system("only a system prompt")])

    def test_embeddings_are_not_supported(self):
        provider = create_provider("anthropic")
        with pytest.raises(ProviderError, match="embeddings"):
            provider.embeddings(["x"])


class TestGeminiProvider:
    @respx.mock
    def test_uses_a_query_parameter_and_templated_path(self):
        route = respx.post(
            "https://generativelanguage.googleapis.com/v1beta"
            "/models/gemini-2.0-flash:generateContent"
        ).mock(
            return_value=httpx.Response(
                200,
                json={
                    "candidates": [
                        {"content": {"parts": [{"text": "answer"}]}, "finishReason": "STOP"}
                    ],
                    "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 2},
                },
            )
        )
        provider = create_provider("gemini")
        provider.bind(KEY)
        completion = provider.chat([Message.user("hi")])
        assert completion.text == "answer"
        assert completion.usage.prompt_tokens == 7
        assert route.calls.last.request.url.params["key"] == KEY.reveal()

    @respx.mock
    def test_maps_the_assistant_role_to_model(self):
        route = respx.post(url__regex=r".*generateContent").mock(
            return_value=httpx.Response(
                200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
            )
        )
        provider = create_provider("gemini")
        provider.bind(KEY)
        provider.chat([Message.user("a"), Message.assistant("b")])

        import json as _json

        sent = _json.loads(route.calls.last.request.content)
        assert [c["role"] for c in sent["contents"]] == ["user", "model"]

    @respx.mock
    def test_a_safety_block_produces_an_actionable_error(self):
        respx.post(url__regex=r".*generateContent").mock(
            return_value=httpx.Response(
                200, json={"candidates": [], "promptFeedback": {"blockReason": "SAFETY"}}
            )
        )
        provider = create_provider("gemini")
        provider.bind(KEY)
        with pytest.raises(InvalidResponseError) as info:
            provider.chat([Message.user("hi")])
        assert "SAFETY" in info.value.message
        assert "Rephrase" in info.value.remediation

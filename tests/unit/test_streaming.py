"""Tests for streamed answers.

The point of streaming is that text reaches the developer before the response
is finished, so the tests care about three things: that chunks arrive as
separate pieces rather than one lump at the end, that the finished result is
the same result a non-streaming call would have produced, and that abandoning
a stream halfway leaves no wrong state behind.
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx

import vibewithai
from vibewithai.auth import get_auth_manager, reset_auth_manager
from vibewithai.commands.streaming import stream_task
from vibewithai.config import Config
from vibewithai.exceptions import ValidationError
from vibewithai.models import Status, TokenUsage
from vibewithai.providers import close_all_clients
from vibewithai.providers.base import Completion, Message
from vibewithai.providers.streaming import (
    StreamChunk,
    iter_sse,
    supports_streaming,
)

KEY = "sk-proj-streamtestkey1234"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _clean():
    reset_auth_manager()
    yield
    reset_auth_manager()
    close_all_clients()


@pytest.fixture
def config(project) -> Config:
    return Config.default(project_root=project)


def _sse(*deltas: str, done: bool = True) -> bytes:
    """Render ``deltas`` as an OpenAI-style event stream."""
    lines = [f"data: {json.dumps({'choices': [{'delta': {'content': d}}]})}\n\n" for d in deltas]
    if done:
        lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


def _stub(*deltas: str) -> None:
    """Authenticate a provider that streams ``deltas``."""
    respx.get("https://api.openai.com/v1/models").mock(
        return_value=httpx.Response(200, json={"data": []})
    )
    respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(
            200, content=_sse(*deltas), headers={"content-type": "text/event-stream"}
        )
    )
    get_auth_manager().login(KEY)


class TestFrameParsing:
    def test_deltas_are_decoded_in_order(self):
        response = httpx.Response(200, content=_sse("Hello", " ", "world"))
        frames = list(iter_sse(response))
        assert [f["choices"][0]["delta"]["content"] for f in frames] == ["Hello", " ", "world"]

    def test_the_done_sentinel_ends_the_stream(self):
        # Anything after [DONE] is not part of the answer.
        content = _sse("a") + b'data: {"choices":[{"delta":{"content":"leaked"}}]}\n\n'
        assert len(list(iter_sse(httpx.Response(200, content=content)))) == 1

    def test_keepalives_and_comments_are_skipped(self):
        content = b": ping\n\n\n" + _sse("real")
        frames = list(iter_sse(httpx.Response(200, content=content)))
        assert len(frames) == 1

    def test_one_malformed_frame_does_not_abort_the_rest(self):
        # Dropping a frame loses less than discarding a response that is
        # otherwise arriving correctly.
        content = b"data: {not json\n\n" + _sse("survived")
        frames = list(iter_sse(httpx.Response(200, content=content)))
        assert frames[0]["choices"][0]["delta"]["content"] == "survived"

    def test_a_json_array_frame_is_flattened(self):
        # Gemini frames each item of an array separately.
        content = b'data: [{"a": 1}, {"b": 2}]\n\n'
        assert list(iter_sse(httpx.Response(200, content=content))) == [{"a": 1}, {"b": 2}]


class TestChunk:
    def test_str_returns_the_delta_so_print_works(self):
        assert str(StreamChunk(text="hi")) == "hi"

    def test_an_empty_chunk_is_falsey(self):
        assert not StreamChunk(text="")
        assert StreamChunk(text="x")


class TestStreamedAnswer:
    @respx.mock
    def test_the_answer_arrives_in_pieces(self, config):
        _stub("Auth", " lives", " in auth.py.")
        with stream_task("ask", question="Where is authentication?", config=config) as answer:
            chunks = [c.text for c in answer]
        assert chunks == ["Auth", " lives", " in auth.py."]

    @respx.mock
    def test_the_finished_result_holds_the_whole_answer(self, config):
        _stub("Auth", " lives here.")
        answer = stream_task("ask", question="Where is authentication?", config=config)
        result = answer.collect()
        assert result.text == "Auth lives here."
        assert result.status is Status.SUCCESS
        assert result.metadata["streamed"] is True

    @respx.mock
    def test_nothing_is_sent_until_the_stream_is_iterated(self, config):
        _stub("hi")
        before = len(respx.calls)
        stream_task("ask", question="Where is authentication?", config=config)
        assert len(respx.calls) == before, "constructing a stream must not make a request"

    @respx.mock
    def test_the_request_asks_the_provider_to_stream(self, config):
        _stub("hi")
        stream_task("ask", question="Where is authentication?", config=config).collect()
        body = json.loads(respx.calls.last.request.content)
        assert body["stream"] is True

    @respx.mock
    def test_a_streamed_prompt_asks_for_markdown_not_json(self, config):
        # Streaming JSON would be unshowable, so the envelope changes.
        _stub("hi")
        stream_task("ask", question="Where is authentication?", config=config).collect()
        body = json.loads(respx.calls.last.request.content)
        assert "response_format" not in body
        assert "Respond in Markdown" in body["messages"][1]["content"]

    @respx.mock
    def test_estimated_usage_is_declared_as_estimated(self, config):
        # A cost derived from a guess must not look like a measurement.
        _stub("some text")
        result = stream_task("ask", question="Where is authentication?", config=config).collect()
        assert result.metadata["usage_estimated"] is True
        assert any("estimated" in w for w in result.warnings)

    @respx.mock
    def test_an_empty_stream_is_a_warning_not_a_success(self, config):
        _stub()
        result = stream_task("ask", question="Where is authentication?", config=config).collect()
        assert result.status is Status.WARNING


class TestRoutingStillApplies:
    @respx.mock
    def test_a_general_question_streams_without_scanning(self, config):
        _stub("Python is a language.")
        result = stream_task("ask", question="What is Python?", config=config).collect()
        assert result.metadata["scope"]["scope"] == "general"
        assert result.files == 0

    @respx.mock
    def test_a_project_question_still_scans(self, config):
        _stub("It is in auth.py.")
        result = stream_task(
            "ask", question="Where is authentication implemented?", config=config
        ).collect()
        assert result.metadata["scope"]["scope"] == "project"
        assert result.files > 0


class TestCapabilityGate:
    def test_a_structured_task_refuses_to_stream(self):
        # `review` returns findings; half a JSON object helps nobody.
        with pytest.raises(ValidationError, match="cannot stream"):
            stream_task("review", question="anything")

    def test_the_refusal_names_the_alternative(self):
        with pytest.raises(ValidationError, match=r"vibewithai\.review\(\)"):
            stream_task("review", question="anything")

    @pytest.mark.parametrize("task", ["ask", "chat", "explain"])
    def test_prose_tasks_are_allowed(self, task):
        from vibewithai.prompts import task_for

        assert task_for(task).capabilities.supports_streaming


class TestFailureHandling:
    @respx.mock
    def test_a_failure_before_any_text_becomes_an_errored_result(self, config):
        respx.get("https://api.openai.com/v1/models").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        respx.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(500, json={"error": "boom"})
        )
        get_auth_manager().login(KEY)

        answer = stream_task("ask", question="Where is authentication?", config=config)
        chunks = list(answer)
        assert chunks == []
        assert answer.result.status is Status.ERROR
        assert answer.result.error is not None

    def test_streaming_without_a_provider_errors_rather_than_raising(self, config):
        answer = stream_task("ask", question="Where is authentication?", config=config)
        assert list(answer) == []
        assert answer.result.status is Status.ERROR

    def test_offline_mode_refuses_to_stream(self, config):
        answer = stream_task(
            "ask", question="Where is authentication?", config=config.with_overrides(offline=True)
        )
        answer.collect()
        assert answer.result.status is Status.ERROR


class PlainProvider:
    """A third-party backend that implements only the required protocol."""

    name = "openai"
    model = "plain-1"

    def chat(self, messages, **options):
        return Completion(
            text="the whole answer",
            provider=self.name,
            model=self.model,
            usage=TokenUsage(prompt_tokens=11, completion_tokens=7),
        )


class TestNonStreamingProviderFallback:
    def test_a_provider_without_stream_is_not_a_streaming_provider(self):
        assert not supports_streaming(PlainProvider())

    def test_a_provider_with_stream_is_one(self):
        from vibewithai.providers.openai_compat import OpenAICompatibleProvider
        from vibewithai.providers.specs import PROVIDER_SPECS

        assert supports_streaming(OpenAICompatibleProvider(PROVIDER_SPECS["openai"]))

    @respx.mock
    def test_a_non_streaming_provider_delivers_one_chunk(self, config):
        # A caller's loop must work identically against every backend.
        _stub("unused")
        manager = get_auth_manager()
        manager._providers["openai"] = PlainProvider()

        answer = stream_task("ask", question="What is Python?", config=config)
        assert [c.text for c in answer] == ["the whole answer"]

    @respx.mock
    def test_real_usage_from_a_fallback_is_not_marked_estimated(self, config):
        # The provider reported actual numbers, so the cost is not a guess.
        _stub("unused")
        get_auth_manager()._providers["openai"] = PlainProvider()

        result = stream_task("ask", question="What is Python?", config=config).collect()
        assert "usage_estimated" not in result.metadata
        assert result.usage.total_tokens == 18


class TestStreamProtocol:
    @respx.mock
    def test_text_accumulates_as_chunks_arrive(self, config):
        _stub("one ", "two")
        answer = stream_task("ask", question="What is Python?", config=config)
        seen = []
        for _ in answer:
            seen.append(answer.text)
        assert seen == ["one ", "one two"]

    @respx.mock
    def test_consuming_twice_is_refused(self, config):
        _stub("hi")
        answer = stream_task("ask", question="What is Python?", config=config)
        answer.collect()
        with pytest.raises(RuntimeError, match="already been consumed"):
            list(answer)

    @respx.mock
    def test_abandoning_a_stream_closes_it(self, config):
        _stub("a", "b", "c")
        with stream_task("ask", question="What is Python?", config=config) as answer:
            for _ in answer:
                break
        assert "closed" in repr(answer)

    @respx.mock
    def test_a_completion_callback_runs_once_the_stream_ends(self, config):
        _stub("done")
        seen = []
        stream_task("ask", question="What is Python?", config=config).on_complete(
            seen.append
        ).collect()
        assert len(seen) == 1

    @respx.mock
    def test_a_completion_callback_does_not_run_for_an_abandoned_stream(self, config):
        _stub("a", "b", "c")
        seen = []
        answer = stream_task("ask", question="What is Python?", config=config).on_complete(
            seen.append
        )
        for _ in answer:
            break
        answer.close()
        assert seen == []


class TestPublicApi:
    @respx.mock
    def test_stream_is_exported_as_a_function(self):
        # A module of the same name once shadowed this at the package root.
        assert callable(vibewithai.stream)

    @respx.mock
    def test_the_public_helper_streams(self, config):
        _stub("Hello.")
        with vibewithai.stream("What is Python?", config=config) as answer:
            assert [c.text for c in answer] == ["Hello."]

    @respx.mock
    def test_a_session_stream_records_the_exchange(self, config):
        _stub("Auth lives in auth.py.")
        session = vibewithai.chat()
        session._config = config
        session.stream("Where is authentication?").collect()
        assert [t.answer for t in session.history] == ["Auth lives in auth.py."]

    @respx.mock
    def test_an_abandoned_session_stream_is_not_remembered(self, config):
        # A partial answer would mislead every later turn.
        _stub("Auth lives", " in auth.py.")
        session = vibewithai.chat()
        session._config = config
        answer = session.stream("Where is authentication?")
        for _ in answer:
            break
        answer.close()
        assert len(session) == 0


class TestAnthropicFraming:
    def test_delta_text_is_extracted_from_a_content_block_delta(self):
        from vibewithai.providers.anthropic import _delta_text

        frame = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}}
        assert _delta_text(frame) == "hi"

    def test_lifecycle_frames_carry_no_text(self):
        from vibewithai.providers.anthropic import _delta_text

        assert _delta_text({"type": "message_start", "message": {"id": "x"}}) is None
        assert _delta_text({"type": "content_block_stop", "index": 0}) is None


class TestGeminiFraming:
    def test_delta_text_is_extracted_from_a_candidate_part(self):
        from vibewithai.providers.gemini import _delta_text

        frame = {"candidates": [{"content": {"parts": [{"text": "hi"}]}}]}
        assert _delta_text(frame) == "hi"

    def test_a_safety_only_frame_carries_no_text(self):
        from vibewithai.providers.gemini import _delta_text

        assert _delta_text({"candidates": [{"safetyRatings": []}]}) is None


class TestOpenAiFraming:
    def test_a_role_announcement_carries_no_text(self):
        from vibewithai.providers.openai_compat import _delta_text

        assert _delta_text({"choices": [{"delta": {"role": "assistant"}}]}) is None

    def test_a_usage_only_final_frame_carries_no_text(self):
        from vibewithai.providers.openai_compat import _delta_text

        assert _delta_text({"choices": [], "usage": {"prompt_tokens": 5}}) is None


class TestProviderStreamRequests:
    @respx.mock
    def test_anthropic_streams_from_the_messages_endpoint(self):
        from vibewithai.providers.anthropic import AnthropicProvider
        from vibewithai.providers.specs import PROVIDER_SPECS

        route = respx.post("https://api.anthropic.com/v1/messages").mock(
            return_value=httpx.Response(
                200,
                content=(
                    b'data: {"type":"content_block_delta",'
                    b'"delta":{"type":"text_delta","text":"hi"}}\n\n'
                ),
            )
        )
        provider = AnthropicProvider(PROVIDER_SPECS["anthropic"])
        chunks = list(provider.stream([Message.user("q")]))
        assert [c.text for c in chunks] == ["hi"]
        assert json.loads(route.calls.last.request.content)["stream"] is True

    @respx.mock
    def test_gemini_streams_from_the_streaming_method_with_sse_framing(self):
        from vibewithai.providers.gemini import GeminiProvider
        from vibewithai.providers.specs import PROVIDER_SPECS

        route = respx.post(url__regex=r".*streamGenerateContent.*").mock(
            return_value=httpx.Response(
                200, content=b'data: {"candidates":[{"content":{"parts":[{"text":"hi"}]}}]}\n\n'
            )
        )
        provider = GeminiProvider(PROVIDER_SPECS["gemini"])
        chunks = list(provider.stream([Message.user("q")]))
        assert [c.text for c in chunks] == ["hi"]
        assert "alt=sse" in str(route.calls.last.request.url)


class TestCli:
    @respx.mock
    def test_ask_stream_prints_the_answer_as_text(self, project):
        # Written straight to stdout, not through rich: the fragments do not
        # respect word boundaries, so per-chunk wrapping would split words.
        from typer.testing import CliRunner

        from vibewithai.cli import app

        _stub("Auth lives ", "in auth.py.")
        result = CliRunner().invoke(
            app, ["ask", "Where is authentication?", "--stream", "-C", str(project)]
        )
        assert result.exit_code == 0, result.output
        assert "Auth lives in auth.py." in result.output

    def test_ask_stream_reports_a_failure_and_exits_nonzero(self, project):
        from typer.testing import CliRunner

        from vibewithai.cli import app

        # No provider is connected, so the stream cannot start.
        result = CliRunner().invoke(
            app, ["ask", "Where is authentication?", "--stream", "-C", str(project)]
        )
        assert result.exit_code != 0

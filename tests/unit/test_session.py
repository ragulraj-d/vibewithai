"""Tests for multi-turn chat sessions.

The behaviour that justifies a session existing at all is memory: the third
question usually depends on the first answer. Everything else — pinned context,
budgets, provider switching — is in service of that, so the tests concentrate on
what a follow-up question can still see.
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx

import vibewithai
from vibewithai.auth import get_auth_manager, reset_auth_manager
from vibewithai.config import Config
from vibewithai.exceptions import ProviderNotFoundError, ValidationError
from vibewithai.models import CommandResult, Status
from vibewithai.providers import close_all_clients
from vibewithai.session import ChatSession, Turn

KEY = "sk-proj-sessiontestkey12"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _clean():
    reset_auth_manager()
    yield
    reset_auth_manager()
    close_all_clients()


@pytest.fixture
def config(project) -> Config:
    return Config.default(project_root=project)


def _stub(*answers: str) -> None:
    """Authenticate a provider that returns ``answers`` in order."""
    respx.get("https://api.openai.com/v1/models").mock(
        return_value=httpx.Response(200, json={"data": []})
    )
    responses = [
        httpx.Response(
            200,
            json={
                "model": "gpt-4o-mini",
                "choices": [
                    {"message": {"content": json.dumps({"summary": a})}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            },
        )
        for a in answers
    ]
    respx.post("https://api.openai.com/v1/chat/completions").mock(side_effect=responses)
    get_auth_manager().login(KEY)


class TestConstruction:
    def test_chat_without_a_message_returns_a_session(self):
        assert isinstance(vibewithai.chat(), ChatSession)

    def test_chat_with_a_message_still_returns_a_result(self, config):
        # The one-shot form predates sessions and must keep working.
        result = vibewithai.chat("hello", config=config.with_overrides(offline=True))
        assert isinstance(result, CommandResult)

    def test_a_new_session_is_empty(self):
        session = ChatSession()
        assert len(session) == 0
        assert session.history == []
        assert not session.has_context
        assert session.usage.total_tokens == 0

    def test_an_unusable_budget_is_rejected(self):
        with pytest.raises(ValidationError, match="at least 500"):
            ChatSession(max_history_tokens=100)

    def test_repr_summarises_the_state(self):
        assert "turns=0" in repr(ChatSession())


class TestMemory:
    @respx.mock
    def test_a_follow_up_can_see_the_previous_exchange(self, config):
        # The whole reason a session exists: "it" must refer to something.
        _stub("Authentication lives in auth.py.", "Yes, extract the token parsing.")
        session = ChatSession(config=config)
        session.ask("Where is authentication?")
        session.ask("Can we improve it?")

        second = json.loads(respx.calls[-1].request.content)["messages"][1]["content"]
        assert "Where is authentication?" in second
        assert "Authentication lives in auth.py." in second

    @respx.mock
    def test_the_first_question_carries_no_history(self, config):
        _stub("An answer.")
        ChatSession(config=config).ask("First question")
        prompt = json.loads(respx.calls.last.request.content)["messages"][1]["content"]
        assert "Earlier in this conversation" not in prompt

    @respx.mock
    def test_exchanges_are_recorded_in_order(self, config):
        _stub("one", "two")
        session = ChatSession(config=config)
        session.ask("first")
        session.ask("second")

        assert [t.question for t in session.history] == ["first", "second"]
        assert [t.answer for t in session.history] == ["one", "two"]

    @respx.mock
    def test_usage_accumulates_across_turns(self, config):
        _stub("one", "two")
        session = ChatSession(config=config)
        session.ask("first")
        session.ask("second")
        assert session.usage.total_tokens == 140  # (50 + 20) x 2

    @respx.mock
    def test_a_failed_turn_is_not_remembered(self, config):
        # Recording a failure would poison every later prompt with a non-answer.
        respx.get("https://api.openai.com/v1/models").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        respx.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(500, json={"error": "boom"})
        )
        get_auth_manager().login(KEY)

        session = ChatSession(config=config)
        result = session.ask("something")
        assert result.status is Status.ERROR
        assert len(session) == 0


class TestBudget:
    @respx.mock
    def test_the_oldest_turns_are_dropped_when_the_budget_is_exceeded(self, config):
        long_answer = "word " * 400
        _stub(*[long_answer] * 6)
        session = ChatSession(config=config, max_history_tokens=500)
        for i in range(6):
            session.ask(f"question {i}")

        assert len(session) < 6, "history grew without bound"
        # The most recent exchange survives: a follow-up depends on it.
        assert session.history[-1].question == "question 5"

    @respx.mock
    def test_the_two_most_recent_turns_are_never_dropped(self, config):
        huge = "word " * 5000
        _stub(*[huge] * 4)
        session = ChatSession(config=config, max_history_tokens=500)
        for i in range(4):
            session.ask(f"q{i}")
        assert len(session) >= 2

    @respx.mock
    def test_a_generous_budget_keeps_everything(self, config):
        _stub("a", "b", "c")
        session = ChatSession(config=config, max_history_tokens=50_000)
        for q in ("one", "two", "three"):
            session.ask(q)
        assert len(session) == 3


class TestControl:
    @respx.mock
    def test_reset_forgets_the_conversation(self, config):
        _stub("answer")
        session = ChatSession(config=config)
        session.ask("question")
        session.reset()
        assert len(session) == 0
        assert session.usage.total_tokens == 0

    @respx.mock
    def test_after_reset_no_history_is_replayed(self, config):
        _stub("first answer", "second answer")
        session = ChatSession(config=config)
        session.ask("first")
        session.reset()
        session.ask("second")
        prompt = json.loads(respx.calls.last.request.content)["messages"][1]["content"]
        assert "first answer" not in prompt

    def test_switch_provider_pins_a_provider(self):
        session = ChatSession()
        session.switch_provider("groq")
        assert session.provider == "groq"

    def test_switch_provider_normalises_the_name(self):
        session = ChatSession()
        session.switch_provider("  GROQ  ")
        assert session.provider == "groq"

    def test_switch_provider_rejects_an_unknown_name(self):
        with pytest.raises(ProviderNotFoundError):
            ChatSession().switch_provider("not-a-provider")

    def test_switching_to_none_restores_automatic_selection(self):
        session = ChatSession(provider="groq")
        session.switch_provider(None)
        assert session.provider is None

    def test_clear_context_forces_a_rebuild(self, config):
        session = ChatSession(config=config)
        session.clear_context()
        assert not session.has_context


class TestValidation:
    def test_an_empty_question_is_rejected(self):
        session = ChatSession()
        for empty in ("", "   "):
            with pytest.raises(ValidationError):
                session.ask(empty)


class TestRoutingStillApplies:
    @respx.mock
    def test_a_general_question_mid_conversation_still_skips_the_scan(self, config):
        _stub("Python is a language.")
        session = ChatSession(config=config)
        result = session.ask("What is Python?")
        assert result.metadata["scope"]["scope"] == "general"
        assert result.files == 0

    @respx.mock
    def test_a_project_question_still_scans(self, config):
        _stub("It lives in auth.py.")
        session = ChatSession(config=config)
        result = session.ask("Where is authentication implemented?")
        assert result.metadata["scope"]["scope"] == "project"
        assert result.files > 0


class TestSerialisation:
    @respx.mock
    def test_to_dict_is_json_serialisable(self, config):
        _stub("answer")
        session = ChatSession(config=config)
        session.ask("question")
        payload = json.loads(json.dumps(session.to_dict()))
        assert payload["turns"][0]["question"] == "question"
        assert payload["usage"]["total_tokens"] == 70

    @respx.mock
    def test_the_transcript_never_contains_the_credential(self, config):
        _stub("answer")
        session = ChatSession(config=config)
        session.ask("question")
        assert KEY not in json.dumps(session.to_dict())


class TestTurn:
    def test_renders_as_two_messages(self):
        turn = Turn(question="q", answer="a")
        messages = turn.as_messages()
        assert [m.role.value for m in messages] == ["user", "assistant"]

    def test_is_immutable(self):
        turn = Turn(question="q", answer="a")
        with pytest.raises(AttributeError):
            turn.answer = "changed"  # type: ignore[misc]


class TestIterationProtocol:
    @respx.mock
    def test_a_session_is_iterable_and_sized(self, config):
        _stub("one", "two")
        session = ChatSession(config=config)
        session.ask("first")
        session.ask("second")
        assert len(list(session)) == len(session) == 2

"""Tests that per-call ``model`` and ``temperature`` overrides reach the model.

A parameter that is accepted and then silently discarded is worse than one that
does not exist: the caller believes they pinned a cheap model and gets billed
for the default. This happened once — four commands took the overrides and
dropped them — so the structural test below covers every command at once rather
than only the four that were wrong.
"""

from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path

import httpx
import pytest
import respx

import vibewithai
from vibewithai.auth import get_auth_manager, reset_auth_manager
from vibewithai.commands import api
from vibewithai.config import Config
from vibewithai.providers import close_all_clients

KEY = "sk-proj-overridetestkey12"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _clean():
    reset_auth_manager()
    yield
    reset_auth_manager()
    close_all_clients()


@pytest.fixture
def config(project) -> Config:
    return Config.default(project_root=project)


def _stub() -> None:
    respx.get("https://api.openai.com/v1/models").mock(
        return_value=httpx.Response(200, json={"data": []})
    )
    respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "model": "gpt-4o",
                "choices": [
                    {
                        "message": {"content": json.dumps({"summary": "ok"})},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )
    )
    get_auth_manager().login(KEY)


def _forwarding_commands() -> list[tuple[str, ast.Call]]:
    """Return every ``execute_task`` call made by a command taking overrides.

    Read from the source rather than by calling each command, because the
    argument each command needs differs and the property under test is purely
    about how the call is written.
    """
    tree = ast.parse(Path(inspect.getfile(api)).read_text(encoding="utf-8"))
    found: list[tuple[str, ast.Call]] = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name.startswith("_"):
            continue
        params = {a.arg for a in node.args.args} | {a.arg for a in node.args.kwonlyargs}
        if not {"model", "temperature"} <= params:
            continue
        for inner in ast.walk(node):
            if (
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Name)
                and inner.func.id == "execute_task"
            ):
                found.append((node.name, inner))
    return found


class TestEveryCommandForwardsItsOverrides:
    def test_the_scan_finds_the_commands(self):
        # Guards the test itself: a rename that broke the AST walk would
        # otherwise make this file pass by examining nothing.
        assert len(_forwarding_commands()) >= 10

    @pytest.mark.parametrize("override", ["model", "temperature"])
    def test_the_override_is_passed_through(self, override):
        wrong = [
            name
            for name, call in _forwarding_commands()
            if not any(
                kw.arg == override and isinstance(kw.value, ast.Name) and kw.value.id == override
                for kw in call.keywords
            )
        ]
        assert not wrong, f"these commands accept {override} but never forward it: {wrong}"


class TestTheOverrideReachesTheProvider:
    @respx.mock
    def test_debug_sends_the_requested_model(self, config):
        # One end-to-end check that the AST property means what it claims.
        _stub()
        vibewithai.debug("KeyError: 'user_id'", config=config, model="gpt-4o", temperature=0.7)
        sent = json.loads(respx.calls.last.request.content)
        assert sent["model"] == "gpt-4o"
        assert sent["temperature"] == 0.7

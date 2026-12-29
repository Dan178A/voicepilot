"""Tests for the ConversationRelay WebSocket endpoint (spec §6)."""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from voicepilot.agent import GREETING
from voicepilot.config import Settings
from voicepilot.db import init_db, make_engine, make_sessionmaker
from voicepilot.llm import FakeLLM, LLMError, LLMReply
from voicepilot.main import create_app
from voicepilot.relay import AGENT_ERROR_TEXT
from voicepilot.repo import Repo

T = TypeVar("T")
POLL_TIMEOUT = 3.0


def _with_repo(settings: Settings, fn: Callable[[Repo], Awaitable[T]]) -> T:
    """Run ``fn(repo)`` against the app database in a short-lived event loop."""

    async def run() -> T:
        engine = make_engine(settings.database_url)
        try:
            await init_db(engine)
            async with make_sessionmaker(engine)() as session:
                return await fn(Repo(session))
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _wait_for(
    settings: Settings, fn: Callable[[Repo], Awaitable[T]], timeout: float = POLL_TIMEOUT
) -> T:
    deadline = time.monotonic() + timeout
    while True:
        result = _with_repo(settings, fn)
        if result or time.monotonic() >= deadline:
            return result
        time.sleep(0.02)


def _create_call(settings: Settings, sid: str = "CA1") -> str:
    async def setup(repo: Repo) -> str:
        call = await repo.create_call(
            "inbound", "+15551230001", "+15550100000", twilio_call_sid=sid
        )
        return call.id

    return _with_repo(settings, setup)


def _turns(settings: Settings, call_id: str) -> list[tuple[str, str]]:
    async def fetch(repo: Repo) -> list[tuple[str, str]]:
        turns = await repo.list_turns(call_id)
        return [(turn.role, turn.text) for turn in turns]

    return _with_repo(settings, fetch)


def _ok_transport(
    seen: list[httpx.Request] | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200)

    return httpx.MockTransport(handler)


class _RaisingLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMReply:
        self.calls += 1
        raise LLMError("upstream down")


def test_setup_sends_greeting_and_prompt_returns_reply(settings_factory):
    settings = settings_factory()
    call_id = _create_call(settings, "CA-RELAY-1")
    app = create_app(settings, http_transport=_ok_transport())
    with TestClient(app) as client:
        app.state.llm = FakeLLM([LLMReply("Of course. What is your name?", [])])
        with client.websocket_connect(f"/ws/relay/{call_id}") as ws:
            ws.send_json({"type": "setup", "callSid": "CA-RELAY-1"})
            assert ws.receive_json() == {"type": "text", "token": GREETING, "last": True}

            ws.send_json(
                {"type": "prompt", "voicePrompt": "I need help for my mother", "last": True}
            )
            assert ws.receive_json() == {
                "type": "text",
                "token": "Of course. What is your name?",
                "last": True,
            }
    assert _turns(settings, call_id) == [
        ("caller", "I need help for my mother"),
        ("assistant", "Of course. What is your name?"),
    ]


def test_interrupt_cancels_in_flight_reply(settings_factory):
    settings = settings_factory()
    call_id = _create_call(settings, "CA-RELAY-2")
    app = create_app(settings, http_transport=_ok_transport())
    with TestClient(app) as client:
        app.state.llm = FakeLLM([LLMReply("This should never be sent", [])], delay=0.6)
        with client.websocket_connect(f"/ws/relay/{call_id}") as ws:
            ws.send_json({"type": "prompt", "voicePrompt": "hello", "last": True})
            time.sleep(0.15)

            async def caller_turn_saved(repo: Repo) -> bool:
                return any(t.role == "caller" for t in await repo.list_turns(call_id))

            assert _wait_for(settings, caller_turn_saved)

            ws.send_json({"type": "interrupt"})

            async def interrupt_saved(repo: Repo) -> bool:
                turns = await repo.list_turns(call_id)
                return any(t.role == "system" and t.text == "caller interrupted" for t in turns)

            assert _wait_for(settings, interrupt_saved)

            ws.send_json({"type": "end"})

            async def finalized(repo: Repo) -> bool:
                call = await repo.get_call(call_id)
                return call is not None and call.outcome_json is not None

            assert _wait_for(settings, finalized)

    turns = _turns(settings, call_id)
    assert turns == [
        ("caller", "hello"),
        ("system", "caller interrupted"),
    ]
    assert not any(role == "assistant" for role, _ in turns)


def test_end_finalizes_call_and_delivers_webhook(settings_factory):
    seen: list[httpx.Request] = []
    settings = settings_factory(client_webhook_url="https://crm.test/hook")
    call_id = _create_call(settings, "CA-RELAY-3")
    outcome_json = json.dumps(
        {
            "intent": "general_question",
            "summary": "Caller said hi.",
            "outcome": "information_only",
            "urgency": "low",
            "needs_followup": False,
            "key_points": [],
            "red_flags": [],
        }
    )
    app = create_app(settings, http_transport=_ok_transport(seen))
    with TestClient(app) as client:
        app.state.llm = FakeLLM([LLMReply("Bye", []), LLMReply(outcome_json, [])])
        with client.websocket_connect(f"/ws/relay/{call_id}") as ws:
            ws.send_json({"type": "setup"})
            assert ws.receive_json()["token"] == GREETING

            ws.send_json({"type": "prompt", "voicePrompt": "hi", "last": True})
            assert ws.receive_json() == {"type": "text", "token": "Bye", "last": True}

            ws.send_json({"type": "end"})

            async def finalized(repo: Repo) -> bool:
                call = await repo.get_call(call_id)
                deliveries = await repo.list_deliveries(call_id)
                return (
                    call is not None
                    and call.status == "completed"
                    and call.outcome_json is not None
                    and bool(deliveries)
                    and deliveries[0].status == "sent"
                )

            assert _wait_for(settings, finalized)

    async def fetch(repo: Repo) -> tuple[Any, list[Any]]:
        call = await repo.get_call(call_id)
        deliveries = await repo.list_deliveries(call_id)
        return call, deliveries

    call, deliveries = _with_repo(settings, fetch)
    assert call.status == "completed"
    assert call.ended_at is not None
    assert call.outcome_json == json.loads(outcome_json)
    assert call.summary == "Caller said hi."
    assert len(deliveries) == 1
    assert deliveries[0].status == "sent"
    assert len(seen) == 1
    assert seen[0].headers["X-VoicePilot-Event"] == "call.completed"
    assert _turns(settings, call_id) == [
        ("caller", "hi"),
        ("assistant", "Bye"),
    ]


def test_llm_error_sends_fallback_and_ws_stays_up(settings_factory):
    settings = settings_factory()
    call_id = _create_call(settings, "CA-RELAY-4")
    app = create_app(settings, http_transport=_ok_transport())
    with TestClient(app) as client:
        llm = _RaisingLLM()
        app.state.llm = llm
        with client.websocket_connect(f"/ws/relay/{call_id}") as ws:
            ws.send_json({"type": "prompt", "voicePrompt": "hi", "last": True})
            assert ws.receive_json() == {
                "type": "text",
                "token": AGENT_ERROR_TEXT,
                "last": True,
            }
            # The websocket is still usable after the agent error.
            ws.send_json({"type": "dtmf", "digit": "1"})
            ws.send_json({"type": "setup"})
            assert ws.receive_json() == {"type": "text", "token": GREETING, "last": True}
    assert llm.calls == 1
    turns = _turns(settings, call_id)
    assert ("caller", "hi") in turns
    assert ("assistant", AGENT_ERROR_TEXT) in turns
    assert ("system", "dtmf: 1") in turns


def test_unknown_call_closes_with_1008(settings_factory):
    settings = settings_factory()
    app = create_app(settings, http_transport=_ok_transport())
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/ws/relay/missing-call-id") as ws:
                ws.receive_json()
    assert exc_info.value.code == 1008

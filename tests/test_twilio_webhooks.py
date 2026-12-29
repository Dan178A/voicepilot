import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

from voicepilot.config import Settings
from voicepilot.db import init_db, make_engine, make_sessionmaker
from voicepilot.llm import FakeLLM, LLMReply
from voicepilot.main import create_app
from voicepilot.repo import Repo
from voicepilot.timeutil import utcnow

VOICE_PATH = "/webhooks/twilio/voice"
STATUS_PATH = "/webhooks/twilio/status"
INBOUND_PARAMS = {"CallSid": "CA100", "From": "+15551230001", "To": "+15550100000"}


def post_form(
    client: TestClient,
    path: str,
    params: dict[str, str],
    token: str = "test-auth-token",
    base: str = "https://example.test",
) -> httpx.Response:
    signature = RequestValidator(token).compute_signature(base + path, params)
    return client.post(path, data=params, headers={"X-Twilio-Signature": signature})


def _with_repo(settings: Settings, fn: Callable[[Repo], Awaitable[Any]]) -> Any:
    """Run ``fn(repo)`` against the test database in a short-lived event loop."""

    async def run() -> Any:
        engine = make_engine(settings.database_url)
        try:
            await init_db(engine)
            async with make_sessionmaker(engine)() as session:
                return await fn(Repo(session))
        finally:
            await engine.dispose()

    return asyncio.run(run())


def test_voice_rejects_invalid_signature(settings_factory):
    settings = settings_factory()
    app = create_app(settings)
    with TestClient(app) as client:
        no_header = client.post(VOICE_PATH, data=INBOUND_PARAMS)
        bad_signature = post_form(client, VOICE_PATH, INBOUND_PARAMS, token="wrong-token")
    assert no_header.status_code == 403
    assert bad_signature.status_code == 403
    assert _with_repo(settings, lambda repo: repo.list_calls()) == []


def test_voice_returns_connect_conversation_relay(settings_factory):
    settings = settings_factory()
    app = create_app(settings)
    with TestClient(app) as client:
        response = post_form(client, VOICE_PATH, INBOUND_PARAMS)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/xml"
    text = response.text
    assert '<Response><Connect action="https://example.test/webhooks/twilio/connect/' in text
    assert '<ConversationRelay url="wss://example.test/ws/relay/' in text
    assert 'voice="en-US-Journey-O" language="en-US"' in text
    calls = _with_repo(settings, lambda repo: repo.list_calls())
    assert len(calls) == 1
    call = calls[0]
    assert call.twilio_call_sid == "CA100"
    assert call.direction == "inbound"
    assert call.from_number == "+15551230001"
    assert call.to_number == "+15550100000"
    assert f'action="https://example.test/webhooks/twilio/connect/{call.id}"' in text
    assert f'url="wss://example.test/ws/relay/{call.id}"' in text


def test_voice_replay_same_callsid_is_idempotent(settings_factory):
    settings = settings_factory()
    app = create_app(settings)
    with TestClient(app) as client:
        first = post_form(client, VOICE_PATH, INBOUND_PARAMS)
        second = post_form(client, VOICE_PATH, INBOUND_PARAMS)
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.text == second.text
    calls = _with_repo(settings, lambda repo: repo.list_calls())
    assert len(calls) == 1
    action = f"https://example.test/webhooks/twilio/connect/{calls[0].id}"
    assert action in first.text
    assert action in second.text


def test_missing_auth_token_fails_closed(settings_factory):
    settings = settings_factory(twilio_auth_token="")
    app = create_app(settings)
    with TestClient(app) as client:
        signed_empty = post_form(client, VOICE_PATH, INBOUND_PARAMS, token="")
        signed_other = post_form(client, VOICE_PATH, INBOUND_PARAMS, token="other-token")
    assert signed_empty.status_code == 403
    assert signed_other.status_code == 403
    assert _with_repo(settings, lambda repo: repo.list_calls()) == []


@pytest.mark.parametrize(
    "params",
    [
        {"CallSid": "CA-MISSING-1", "To": "+15550100000"},
        {"CallSid": "CA-MISSING-2", "From": "+15551230001"},
        {"CallSid": "CA-MISSING-3", "From": "", "To": "+15550100000"},
        {"CallSid": "CA-MISSING-4", "From": "+15551230001", "To": "   "},
    ],
)
def test_voice_missing_from_or_to_returns_400_without_creating_call(settings_factory, params):
    settings = settings_factory()
    app = create_app(settings)
    with TestClient(app) as client:
        response = post_form(client, VOICE_PATH, params)
    assert response.status_code == 400
    assert response.json() == {"detail": "missing From/To"}
    assert _with_repo(settings, lambda repo: repo.list_calls()) == []


def test_voice_with_followup_marks_followup_placed(settings_factory):
    settings = settings_factory()
    app = create_app(settings)

    async def setup(repo: Repo) -> int:
        original = await repo.create_call(
            "inbound", "+15550100000", "+15551230001", twilio_call_sid="CA-ORIGINAL"
        )
        followup = await repo.create_followup(
            original.id, "+15551230001", "callback", utcnow(), "America/New_York"
        )
        return followup.id

    followup_id = _with_repo(settings, setup)
    params = {"CallSid": "CA300", "From": "+15550100000", "To": "+15551230001"}
    path = f"{VOICE_PATH}?followup_id={followup_id}"
    with TestClient(app) as client:
        response = post_form(client, path, params)
    assert response.status_code == 200
    call = _with_repo(settings, lambda repo: repo.get_call_by_sid("CA300"))
    assert call is not None
    assert call.direction == "outbound"
    followup = _with_repo(settings, lambda repo: repo.get_followup(followup_id))
    assert followup is not None
    assert followup.status == "placed"


def test_connect_transfers_to_human_when_requested(settings_factory):
    settings = settings_factory()
    app = create_app(settings)

    async def setup(repo: Repo) -> str:
        call = await repo.create_call(
            "inbound", "+15551230001", "+15550100000", twilio_call_sid="CA200"
        )
        await repo.set_transfer_requested(call.id, "caller asked for a human")
        return call.id

    call_id = _with_repo(settings, setup)
    with TestClient(app) as client:
        response = post_form(client, f"/webhooks/twilio/connect/{call_id}", {"CallSid": "CA200"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/xml"
    assert response.text == "<Response><Dial>+15550100001</Dial></Response>"
    call = _with_repo(settings, lambda repo: repo.get_call(call_id))
    assert call is not None
    assert call.status == "transferred"
    assert call.ended_at is not None


def test_connect_hangs_up_and_completes(settings_factory):
    settings = settings_factory()
    app = create_app(settings)

    async def setup(repo: Repo) -> str:
        call = await repo.create_call(
            "inbound", "+15551230001", "+15550100000", twilio_call_sid="CA201"
        )
        return call.id

    call_id = _with_repo(settings, setup)
    with TestClient(app) as client:
        response = post_form(client, f"/webhooks/twilio/connect/{call_id}", {"CallSid": "CA201"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/xml"
    assert response.text == "<Response><Hangup/></Response>"
    call = _with_repo(settings, lambda repo: repo.get_call(call_id))
    assert call is not None
    assert call.status == "completed"
    assert call.ended_at is not None


def test_connect_unknown_call_returns_404(settings_factory):
    settings = settings_factory()
    app = create_app(settings)
    with TestClient(app) as client:
        response = post_form(
            client, "/webhooks/twilio/connect/does-not-exist", {"CallSid": "CA404"}
        )
    assert response.status_code == 404


def test_status_callback_updates_by_sid_idempotently(settings_factory):
    settings = settings_factory()
    app = create_app(settings)
    with TestClient(app) as client:
        voice = post_form(client, VOICE_PATH, INBOUND_PARAMS)
        assert voice.status_code == 200

        in_progress = post_form(
            client, STATUS_PATH, {"CallSid": "CA100", "CallStatus": "in-progress"}
        )
        assert in_progress.status_code == 204
        call = _with_repo(settings, lambda repo: repo.get_call_by_sid("CA100"))
        assert call is not None
        assert call.status == "in_progress"
        assert call.ended_at is None

        completed = post_form(client, STATUS_PATH, {"CallSid": "CA100", "CallStatus": "completed"})
        assert completed.status_code == 204
        done = _with_repo(settings, lambda repo: repo.get_call_by_sid("CA100"))
        assert done is not None
        assert done.status == "completed"
        assert done.ended_at is not None
        ended_at = done.ended_at

        replay = post_form(client, STATUS_PATH, {"CallSid": "CA100", "CallStatus": "completed"})
        assert replay.status_code == 204
        again = _with_repo(settings, lambda repo: repo.get_call_by_sid("CA100"))
        assert again is not None
        assert again.status == "completed"
        assert again.ended_at == ended_at


def test_status_never_downgrades_terminal_or_in_progress_status(settings_factory):
    settings = settings_factory()
    app = create_app(settings)
    with TestClient(app) as client:
        assert post_form(client, VOICE_PATH, INBOUND_PARAMS).status_code == 200

        def send(call_status: str) -> int:
            return post_form(
                client, STATUS_PATH, {"CallSid": "CA100", "CallStatus": call_status}
            ).status_code

        assert send("in-progress") == 204
        call = _with_repo(settings, lambda repo: repo.get_call_by_sid("CA100"))
        assert call is not None
        assert call.status == "in_progress"

        # queued/ringing after in-progress must not downgrade the status.
        assert send("queued") == 204
        assert send("ringing") == 204
        call = _with_repo(settings, lambda repo: repo.get_call_by_sid("CA100"))
        assert call is not None
        assert call.status == "in_progress"

        # completed is terminal: in-progress/queued after it keep it completed.
        assert send("completed") == 204
        call = _with_repo(settings, lambda repo: repo.get_call_by_sid("CA100"))
        assert call is not None
        assert call.status == "completed"
        ended_at = call.ended_at
        assert ended_at is not None

        assert send("in-progress") == 204
        assert send("queued") == 204
        assert send("ringing") == 204
        call = _with_repo(settings, lambda repo: repo.get_call_by_sid("CA100"))
        assert call is not None
        assert call.status == "completed"
        assert call.ended_at == ended_at


def test_status_unknown_sid_is_no_content(settings_factory):
    settings = settings_factory()
    app = create_app(settings)
    with TestClient(app) as client:
        response = post_form(client, STATUS_PATH, {"CallSid": "CA999", "CallStatus": "completed"})
    assert response.status_code == 204
    assert response.content == b""


def test_status_completed_triggers_finalize_once(settings_factory):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    settings = settings_factory(client_webhook_url="https://crm.test/hook")
    app = create_app(settings, http_transport=httpx.MockTransport(handler))
    outcome_json = json.dumps(
        {
            "intent": "new_lead",
            "summary": "Caller needs help",
            "outcome": "qualified",
            "urgency": "high",
            "needs_followup": True,
            "key_points": [],
            "red_flags": [],
        }
    )
    with TestClient(app) as client:
        voice = post_form(client, VOICE_PATH, INBOUND_PARAMS)
        assert voice.status_code == 200

        async def add_turns(repo: Repo) -> str:
            call = await repo.get_call_by_sid("CA100")
            assert call is not None
            await repo.add_turn(call.id, "caller", "I need help for my mom")
            await repo.add_turn(call.id, "assistant", "I can help with that.")
            return call.id

        call_id = _with_repo(settings, add_turns)
        llm = FakeLLM([LLMReply(outcome_json, [])])
        app.state.llm = llm

        first = post_form(client, STATUS_PATH, {"CallSid": "CA100", "CallStatus": "completed"})
        assert first.status_code == 204
        second = post_form(client, STATUS_PATH, {"CallSid": "CA100", "CallStatus": "completed"})
        assert second.status_code == 204

    call = _with_repo(settings, lambda repo: repo.get_call(call_id))
    assert call is not None
    assert call.status == "completed"
    assert call.ended_at is not None
    assert call.outcome_json is not None
    assert call.outcome_json["outcome"] == "qualified"
    assert call.summary == "Caller needs help"
    deliveries = _with_repo(settings, lambda repo: repo.list_deliveries(call_id))
    assert len(deliveries) == 1
    assert deliveries[0].status == "sent"
    assert len(llm.calls) == 1
    assert len(seen) == 1
    assert seen[0].headers["X-VoicePilot-Event"] == "call.completed"


def test_status_does_not_overwrite_transferred(settings_factory):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    settings = settings_factory(client_webhook_url="https://crm.test/hook")
    app = create_app(settings, http_transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        voice = post_form(client, VOICE_PATH, INBOUND_PARAMS)
        assert voice.status_code == 200

        async def mark_transferred(repo: Repo) -> str:
            call = await repo.get_call_by_sid("CA100")
            assert call is not None
            await repo.add_turn(call.id, "caller", "I want a person")
            await repo.set_transfer_requested(call.id, "caller asked for a human")
            await repo.update_call_status(call.id, "transferred")
            return call.id

        call_id = _with_repo(settings, mark_transferred)

        for call_status in ("completed", "failed"):
            response = post_form(
                client, STATUS_PATH, {"CallSid": "CA100", "CallStatus": call_status}
            )
            assert response.status_code == 204

    call = _with_repo(settings, lambda repo: repo.get_call(call_id))
    assert call is not None
    assert call.status == "transferred"
    assert call.ended_at is not None
    assert call.outcome_json is not None
    # transfer_requested drives the fallback outcome, not the status string.
    assert call.outcome_json["outcome"] == "transferred"
    deliveries = _with_repo(settings, lambda repo: repo.list_deliveries(call_id))
    assert len(deliveries) == 1
    assert len(seen) == 1

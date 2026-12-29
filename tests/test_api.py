"""Tests for the admin API: auth, masked phones, call detail and lists (spec §5)."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TypeVar

import pytest
from fastapi.testclient import TestClient

from voicepilot.api import mask_phone
from voicepilot.config import Settings
from voicepilot.db import init_db, make_engine, make_sessionmaker
from voicepilot.main import create_app
from voicepilot.repo import Repo

T = TypeVar("T")
API_KEY = "dev-admin-key"
CALLER_PHONE = "+15551230001"
BUSINESS_NUMBER = "+15550100000"
DUE_AT = datetime(2027, 1, 2, 15, 0, tzinfo=UTC)
OUTCOME = {
    "intent": "new_lead",
    "summary": "Ana needs daily help for her mother.",
    "outcome": "qualified",
    "urgency": "high",
    "needs_followup": True,
    "key_points": ["daily help"],
    "red_flags": [],
}


def _with_repo(settings: Settings, fn: Callable[[Repo], Awaitable[T]]) -> T:
    async def run() -> T:
        engine = make_engine(settings.database_url)
        try:
            await init_db(engine)
            async with make_sessionmaker(engine)() as session:
                return await fn(Repo(session))
        finally:
            await engine.dispose()

    return asyncio.run(run())


@pytest.fixture
def seeded(settings_factory):
    settings = settings_factory()

    async def seed(repo: Repo) -> dict[str, str]:
        call = await repo.create_call("inbound", CALLER_PHONE, BUSINESS_NUMBER)
        await repo.add_turn(call.id, "caller", "I need help for my mom")
        await repo.add_turn(call.id, "assistant", "I can help. What is your name?")
        await repo.upsert_lead(
            call.id,
            {
                "full_name": "Ana Rivera",
                "phone": CALLER_PHONE,
                "relationship": "daughter",
                "care_needs": "daily help",
                "state": "FL",
                "zip": "33101",
                "urgency": "high",
                "consent": True,
                "qualified": True,
                "score": 100,
            },
        )
        await repo.set_form_answer(call.id, "home_care_intake", "full_name", "Ana Rivera")
        await repo.set_form_answer(call.id, "home_care_intake", "care_needs", "daily help")
        await repo.set_form_answer(call.id, "other_form", "note", "VIP")
        await repo.set_outcome(call.id, OUTCOME["summary"], OUTCOME)
        await repo.create_followup(
            call.id, CALLER_PHONE, "Check in with Ana", DUE_AT, "America/New_York"
        )
        await repo.create_alert(call.id, "urgent_help", "Needs help soon")

        pending = await repo.create_call("inbound", "+15551230002", BUSINESS_NUMBER)
        assert await repo.claim_finalization(pending.id) is True
        return {"call_id": call.id, "pending_id": pending.id}

    return settings, _with_repo(settings, seed)


@pytest.fixture
def client(seeded):
    settings, ids = seeded
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client, ids


def test_mask_phone():
    assert mask_phone("+15551230001") == "***0001"
    assert mask_phone("1234") == "***1234"
    assert mask_phone("123") == "***"
    assert mask_phone("12") == "***"
    assert mask_phone("") == "***"


def test_calls_requires_api_key(client):
    test_client, _ = client
    r = test_client.get("/api/calls")
    assert r.status_code == 401
    assert r.json() == {"detail": "invalid api key"}

    r = test_client.get("/api/calls", headers={"X-API-Key": "wrong-key"})
    assert r.status_code == 401
    assert r.json() == {"detail": "invalid api key"}


def test_list_calls_masks_phones_and_exposes_outcome(client):
    test_client, ids = client
    r = test_client.get("/api/calls", headers={"X-API-Key": API_KEY})
    assert r.status_code == 200
    calls = r.json()
    assert len(calls) == 2
    by_id = {c["id"]: c for c in calls}
    call = by_id[ids["call_id"]]
    assert call["from_number"] == "***0001"
    assert call["to_number"] == "***0000"
    assert call["direction"] == "inbound"
    assert call["status"] == "queued"
    assert call["summary"] == "Ana needs daily help for her mother."
    assert call["outcome"] == OUTCOME
    assert call["started_at"]
    assert call["ended_at"] is None
    assert set(call) == {
        "id",
        "direction",
        "from_number",
        "to_number",
        "status",
        "started_at",
        "ended_at",
        "summary",
        "outcome",
    }
    # Pending finalization marker is never leaked.
    assert by_id[ids["pending_id"]]["outcome"] is None
    assert "_pending" not in r.text
    assert CALLER_PHONE not in r.text
    assert BUSINESS_NUMBER not in r.text


def test_list_calls_limit_is_clamped(client):
    test_client, _ = client
    headers = {"X-API-Key": API_KEY}
    assert len(test_client.get("/api/calls?limit=1", headers=headers).json()) == 1
    assert len(test_client.get("/api/calls?limit=0", headers=headers).json()) == 1
    assert len(test_client.get("/api/calls?limit=999", headers=headers).json()) == 2


def test_call_detail_includes_transcript_lead_form_followups_and_alerts(client):
    test_client, ids = client
    r = test_client.get(f"/api/calls/{ids['call_id']}", headers={"X-API-Key": API_KEY})
    assert r.status_code == 200
    data = r.json()
    assert set(data) == {"call", "transcript", "lead", "form_answers", "followups", "alerts"}
    assert data["call"]["id"] == ids["call_id"]
    assert data["call"]["from_number"] == "***0001"

    assert [(t["role"], t["text"]) for t in data["transcript"]] == [
        ("caller", "I need help for my mom"),
        ("assistant", "I can help. What is your name?"),
    ]
    assert all(t["interrupted"] is False for t in data["transcript"])
    assert all(t["created_at"] for t in data["transcript"])

    assert data["lead"] == {
        "id": data["lead"]["id"],
        "full_name": "Ana Rivera",
        "phone": "***0001",
        "care_needs": "daily help",
        "state": "FL",
        "urgency": "high",
        "qualified": True,
        "score": 100,
    }

    assert data["form_answers"] == {
        "home_care_intake": {"full_name": "Ana Rivera", "care_needs": "daily help"},
        "other_form": {"note": "VIP"},
    }

    assert len(data["followups"]) == 1
    followup = data["followups"][0]
    assert set(followup) == {"id", "phone", "reason", "status", "due_at", "attempts"}
    assert followup["phone"] == "***0001"
    assert followup["reason"] == "Check in with Ana"
    assert followup["status"] == "scheduled"
    assert followup["attempts"] == 0
    assert followup["due_at"].startswith("2027-01-02T15:00:00")

    assert len(data["alerts"]) == 1
    alert = data["alerts"][0]
    assert set(alert) == {"id", "kind", "message", "status", "created_at"}
    assert alert["kind"] == "urgent_help"
    assert alert["message"] == "Needs help soon"
    assert alert["status"] == "pending"

    assert CALLER_PHONE not in r.text
    assert BUSINESS_NUMBER not in r.text


def test_call_detail_pending_outcome_is_none(client):
    test_client, ids = client
    r = test_client.get(f"/api/calls/{ids['pending_id']}", headers={"X-API-Key": API_KEY})
    assert r.status_code == 200
    data = r.json()
    assert data["call"]["outcome"] is None
    assert data["lead"] is None
    assert data["form_answers"] == {}
    assert data["followups"] == []
    assert data["alerts"] == []
    assert "_pending" not in r.text


def test_unknown_call_returns_404(client):
    test_client, _ = client
    r = test_client.get("/api/calls/does-not-exist", headers={"X-API-Key": API_KEY})
    assert r.status_code == 404
    assert r.json() == {"detail": "call not found"}


def test_leads_list_masks_phone(client):
    test_client, _ = client
    r = test_client.get("/api/leads", headers={"X-API-Key": API_KEY})
    assert r.status_code == 200
    leads = r.json()
    assert len(leads) == 1
    assert set(leads[0]) == {
        "id",
        "full_name",
        "phone",
        "care_needs",
        "state",
        "urgency",
        "qualified",
        "score",
    }
    assert leads[0]["full_name"] == "Ana Rivera"
    assert leads[0]["phone"] == "***0001"
    assert leads[0]["care_needs"] == "daily help"
    assert leads[0]["state"] == "FL"
    assert leads[0]["urgency"] == "high"
    assert leads[0]["qualified"] is True
    assert leads[0]["score"] == 100
    assert CALLER_PHONE not in r.text


def test_alerts_list(client):
    test_client, ids = client
    r = test_client.get("/api/alerts", headers={"X-API-Key": API_KEY})
    assert r.status_code == 200
    alerts = r.json()
    assert len(alerts) == 1
    assert set(alerts[0]) == {"id", "call_id", "kind", "message", "status", "created_at"}
    assert alerts[0]["call_id"] == ids["call_id"]
    assert alerts[0]["kind"] == "urgent_help"
    assert alerts[0]["message"] == "Needs help soon"
    assert alerts[0]["status"] == "pending"
    assert alerts[0]["created_at"]

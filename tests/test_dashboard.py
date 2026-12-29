"""Tests for the public HTML dashboard (spec §5)."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from fastapi.testclient import TestClient

from voicepilot.config import Settings
from voicepilot.db import init_db, make_engine, make_sessionmaker
from voicepilot.main import create_app
from voicepilot.repo import Repo

T = TypeVar("T")
CALLER_PHONE = "+15551230001"
OTHER_PHONE = "+15559998888"
BUSINESS_NUMBER = "+15550100000"
OUTCOME = {
    "intent": "new_lead",
    "summary": "Ana needs daily help.",
    "outcome": "qualified",
    "urgency": "high",
    "needs_followup": True,
    "key_points": [],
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


def _seed(settings: Settings) -> None:
    async def seed(repo: Repo) -> None:
        call = await repo.create_call("inbound", CALLER_PHONE, BUSINESS_NUMBER)
        await repo.set_outcome(call.id, OUTCOME["summary"], OUTCOME)
        pending = await repo.create_call("inbound", OTHER_PHONE, BUSINESS_NUMBER)
        assert await repo.claim_finalization(pending.id) is True

    _with_repo(settings, seed)


def test_dashboard_lists_calls_with_masked_phones_and_outcomes(settings_factory):
    settings = settings_factory()
    _seed(settings)
    app = create_app(settings)
    with TestClient(app) as client:
        r = client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    html = r.text
    assert "VoicePilot" in html
    assert "<title>VoicePilot</title>" in html
    assert "VoicePilot — calls" in html
    assert "***0001" in html
    assert "***8888" in html
    assert "qualified" in html
    assert "Ana needs daily help." in html
    # Pending call has no outcome yet: the cell renders an em dash, not the marker.
    assert ">—<" in html
    assert CALLER_PHONE not in html
    assert OTHER_PHONE not in html
    assert BUSINESS_NUMBER not in html
    assert "_pending" not in html


def test_dashboard_empty_state(settings_factory):
    app = create_app(settings_factory())
    with TestClient(app) as client:
        r = client.get("/")
    assert r.status_code == 200
    assert "VoicePilot" in r.text
    assert "No calls yet." in r.text

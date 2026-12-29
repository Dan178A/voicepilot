"""PostgreSQL integration tests.

Skipped unless ``DATABASE_URL`` points at PostgreSQL. The CI ``postgres`` job
runs this module against a real PostgreSQL 17 service with
``DATABASE_URL=postgresql+asyncpg://voicepilot:voicepilot@localhost:5432/voicepilot``.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from voicepilot.config import Settings
from voicepilot.db import init_db, make_engine, make_sessionmaker
from voicepilot.llm import FakeLLM, LLMReply
from voicepilot.models import Base
from voicepilot.postcall import CallOutcome, finalize_call
from voicepilot.repo import FINALIZATION_PENDING, Repo
from voicepilot.timeutil import ensure_utc, utcnow
from voicepilot.webhooks import WebhookDispatcher

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL", "").startswith("postgresql"),
    reason="requires DATABASE_URL=postgresql+asyncpg://...",
)

VALID = {
    "intent": "new_lead",
    "summary": "Ana needs help",
    "outcome": "qualified",
    "urgency": "high",
    "needs_followup": True,
    "key_points": ["k"],
    "red_flags": [],
}


async def _noop_sleep(seconds: float) -> None:
    return None


@asynccontextmanager
async def _postgres() -> AsyncIterator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]]]:
    """Fresh engine with an empty schema; drops all tables and disposes on exit."""
    engine = make_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await init_db(engine)
        yield engine, make_sessionmaker(engine)
    finally:
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
        finally:
            await engine.dispose()


async def test_calls_turns_and_utc_datetimes_roundtrip_on_postgres():
    async with _postgres() as (_engine, sessionmaker):
        async with sessionmaker() as session:
            repo = Repo(session)
            call = await repo.create_call(
                "inbound", "+15551230001", "+15550100000", twilio_call_sid="CA-PG-1"
            )
            assert call.started_at.tzinfo is not None
            assert ensure_utc(call.started_at) == call.started_at
            assert ensure_utc(call.created_at) == call.created_at

            caller_turn = await repo.add_turn(call.id, "caller", "hi")
            await repo.add_turn(call.id, "assistant", "hello", interrupted=True)
            turns = await repo.list_turns(call.id)
            assert [(turn.role, turn.text) for turn in turns] == [
                ("caller", "hi"),
                ("assistant", "hello"),
            ]
            assert turns[1].interrupted is True
            assert caller_turn.created_at.tzinfo is not None
            assert ensure_utc(caller_turn.created_at) == caller_turn.created_at

            ended = utcnow()
            done = await repo.update_call_status(call.id, "completed", ended_at=ended)
            assert done is not None
            assert done.status == "completed"
            assert done.ended_at == ended
            assert done.started_at == call.started_at

            stored = await Repo(session).get_call(call.id)
            assert stored is not None
            assert stored.started_at == call.started_at
            assert stored.started_at.tzinfo is not None
            assert stored.ended_at is not None
            assert stored.ended_at == ended
            assert stored.ended_at.tzinfo is not None


async def test_leads_form_answers_opt_outs_and_list_calls_on_postgres():
    async with _postgres() as (_engine, sessionmaker):
        async with sessionmaker() as session:
            repo = Repo(session)
            first = await repo.create_call(
                "inbound", "+15551230001", "+15550100000", twilio_call_sid="CA-PG-2"
            )
            await asyncio.sleep(0.01)  # ensure distinct created_at ordering
            second = await repo.create_call(
                "outbound", "+15550100000", "+15551230002", twilio_call_sid="CA-PG-3"
            )

            lead = await repo.upsert_lead(
                first.id,
                {
                    "full_name": "Ana",
                    "phone": "305-555-0123",
                    "care_needs": "daily help",
                    "state": "FL",
                    "zip": "33101",
                    "urgency": "high",
                    "qualified": True,
                    "score": 75,
                },
            )
            assert lead.phone == "+13055550123"
            assert lead.zip_code == "33101"
            assert lead.qualified is True
            assert lead.score == 75
            assert lead.created_at.tzinfo is not None
            found = await repo.find_lead_by_phone("(305) 555-0123")
            assert found is not None
            assert found.id == lead.id

            await repo.set_form_answer(first.id, "home_care_intake", "full_name", "Ana")
            await repo.set_form_answer(first.id, "home_care_intake", "full_name", "Ana Maria")
            await repo.set_form_answer(first.id, "home_care_intake", "urgency", "high")
            assert await repo.get_form_answers(first.id, "home_care_intake") == {
                "full_name": "Ana Maria",
                "urgency": "high",
            }

            await repo.add_opt_out("+13055550123", "asked to stop")
            assert await repo.is_opted_out("(305) 555-0123") is True
            assert await repo.is_opted_out("3055550123") is True
            assert await repo.is_opted_out("+13055550124") is False

            calls = await repo.list_calls()
            assert [call.id for call in calls] == [second.id, first.id]
            assert [call.id for call in await repo.list_calls(limit=1)] == [second.id]


async def test_claim_finalization_and_concurrent_finalize_on_postgres():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        database_url=os.environ["DATABASE_URL"],
        twilio_auth_token="test-auth-token",
        public_base_url="https://example.test",
        client_webhook_url="https://crm.test/hook",
    )

    async with _postgres() as (_engine, sessionmaker):
        async with sessionmaker() as session:
            repo = Repo(session)
            # (1) Conditional UPDATE: claim_finalization returns True once, then False.
            claim_call = await repo.create_call(
                "inbound", "+15551230001", "+15550100000", twilio_call_sid="CA-PG-4"
            )
            assert await repo.claim_finalization(claim_call.id) is True
            assert await repo.claim_finalization(claim_call.id) is False
            claim_id = claim_call.id

            # (2) Two concurrent finalizers race on a second call.
            call = await repo.create_call(
                "inbound", "+15551230001", "+15550100000", twilio_call_sid="CA-PG-5"
            )
            await repo.add_turn(call.id, "caller", "I need help for my mom")
            await repo.add_turn(call.id, "assistant", "I can help with that.")
            call_id = call.id

        async with sessionmaker() as session:
            claimed = await Repo(session).get_call(claim_id)
            assert claimed is not None
            assert claimed.outcome_json == FINALIZATION_PENDING

        llm = FakeLLM([LLMReply(json.dumps(VALID), [])], delay=0.2)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            dispatcher = WebhookDispatcher(sessionmaker, settings, http, sleep=_noop_sleep)

            async def run() -> CallOutcome | None:
                async with sessionmaker() as session:
                    return await finalize_call(call_id, Repo(session), llm, dispatcher)

            results = await asyncio.gather(run(), run())

        winners = [result for result in results if result is not None]
        assert len(winners) == 1
        assert winners[0] == CallOutcome.model_validate(VALID)
        assert len(llm.calls) == 1
        assert len(seen) == 1

        async with sessionmaker() as session:
            repo = Repo(session)
            stored = await repo.get_call(call_id)
            assert stored is not None
            assert stored.outcome_json == VALID
            assert stored.summary == "Ana needs help"
            deliveries = await repo.list_deliveries(call_id)
        assert len(deliveries) == 1
        assert deliveries[0].status == "sent"

        # release_finalization clears the pending marker (SQL NULL) on PostgreSQL too.
        async with sessionmaker() as session:
            await Repo(session).release_finalization(claim_id)
        async with sessionmaker() as session:
            released = await Repo(session).get_call(claim_id)
            assert released is not None
            assert released.outcome_json is None


async def test_create_delivery_duplicate_key_reuses_existing_delivery_on_postgres():
    async with _postgres() as (_engine, sessionmaker):
        async with sessionmaker() as session:
            repo = Repo(session)
            call = await repo.create_call(
                "inbound", "+15551230001", "+15550100000", twilio_call_sid="CA-PG-6"
            )
            # rollback() expires ORM instances; read the ids before it so nothing
            # touches an expired attribute (lazy load would fail under asyncpg).
            call_id = call.id
            key = f"call.completed:{call_id}"
            first = await repo.create_delivery(
                call_id, "call.completed", "https://crm.test/hook", {"a": 1}, key
            )
            first_id = first.id
            with pytest.raises(IntegrityError):
                await repo.create_delivery(
                    call_id, "call.completed", "https://crm.test/hook", {"a": 1}, key
                )
            await repo.rollback()

            existing = await repo.get_delivery_by_key(key)
            assert existing is not None
            assert existing.id == first_id
            assert existing.attempts == 0
            assert existing.payload_json == {"a": 1}
            deliveries = await repo.list_deliveries(call_id)
            assert [delivery.id for delivery in deliveries] == [first_id]

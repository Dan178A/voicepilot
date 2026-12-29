from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from typing import Annotated

import pytest
import pytest_asyncio
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from voicepilot.db import check_db, get_session, init_db, make_engine, make_sessionmaker
from voicepilot.main import create_app
from voicepilot.models import Call, FormAnswer, Lead, OptOut
from voicepilot.repo import Repo
from voicepilot.timeutil import ensure_utc, utcnow


@pytest_asyncio.fixture
async def db_engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'repo.db'}")
    await init_db(engine)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def sessionmaker(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return make_sessionmaker(db_engine)


@pytest_asyncio.fixture
async def repo(sessionmaker: async_sessionmaker[AsyncSession]) -> AsyncIterator[Repo]:
    async with sessionmaker() as session:
        yield Repo(session)


# --- brief-required cases -------------------------------------------------


async def test_create_call_and_fetch_by_sid(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000", twilio_call_sid="CA1")
    assert call.id and call.direction == "inbound" and call.status == "queued"
    assert (await repo.get_call_by_sid("CA1")).id == call.id
    assert ensure_utc(call.started_at).tzinfo is not None


async def test_create_call_with_same_sid_reuses_call(repo):
    a = await repo.create_call("inbound", "+15551230001", "+15550100000", twilio_call_sid="CA9")
    b = await repo.create_call("inbound", "+15551230001", "+15550100000", twilio_call_sid="CA9")
    assert a.id == b.id


async def test_turns_roundtrip_in_order(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    await repo.add_turn(call.id, "caller", "hi")
    await repo.add_turn(call.id, "assistant", "hello", interrupted=True)
    turns = await repo.list_turns(call.id)
    assert [t.role for t in turns] == ["caller", "assistant"]
    assert turns[1].interrupted is True


async def test_upsert_lead_create_then_update_maps_zip_key(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    lead = await repo.upsert_lead(
        call.id,
        {"full_name": "Ana", "zip": "33101", "urgency": "high", "qualified": True, "score": 65},
    )
    assert lead.zip_code == "33101" and lead.qualified is True and lead.score == 65
    lead2 = await repo.upsert_lead(call.id, {"phone": "+15551230001"})
    assert lead2.id == lead.id and lead2.full_name == "Ana" and lead2.phone == "+15551230001"
    assert (await repo.find_lead_by_phone("+15551230001")).id == lead.id


async def test_form_answers_upsert_and_dict(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    await repo.set_form_answer(call.id, "home_care_intake", "full_name", "Ana")
    await repo.set_form_answer(call.id, "home_care_intake", "full_name", "Ana Maria")
    await repo.set_form_answer(call.id, "home_care_intake", "urgency", "high")
    assert await repo.get_form_answers(call.id, "home_care_intake") == {
        "full_name": "Ana Maria",
        "urgency": "high",
    }


async def test_opt_out_is_idempotent(repo):
    await repo.add_opt_out("+15557654321", "asked to stop")
    await repo.add_opt_out("+15557654321", "again")
    assert await repo.is_opted_out("+15557654321") is True
    assert await repo.is_opted_out("+15550000000") is False


async def test_phone_normalization_in_opt_outs_and_lead_lookup(repo):
    await repo.add_opt_out("+13055550123", "asked to stop")
    assert await repo.is_opted_out("(305) 555-0123") is True
    assert await repo.is_opted_out("3055550123") is True
    assert await repo.is_opted_out("+13055550124") is False

    call = await repo.create_call("inbound", "+13055550123", "+15550100000")
    lead = await repo.upsert_lead(call.id, {"full_name": "Ana", "phone": "(305) 555-0123"})
    assert lead.phone == "+13055550123"
    found = await repo.find_lead_by_phone("3055550123")
    assert found is not None and found.id == lead.id
    assert await repo.find_lead_by_phone("(305) 555-0199") is None

    # Invalid numbers fall back to the raw stripped string.
    await repo.add_opt_out("  abc  ", "weird")
    assert await repo.is_opted_out(" abc ") is True
    assert await repo.find_lead_by_phone("abc") is None


async def test_delivery_lookup_by_key(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    d = await repo.create_delivery(
        call.id, "call.completed", "https://crm.test/hook", {"a": 1}, f"call.completed:{call.id}"
    )
    assert (await repo.get_delivery_by_key(f"call.completed:{call.id}")).id == d.id
    assert await repo.get_delivery_by_key("other") is None


async def test_followup_update_and_lists(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    fu = await repo.create_followup(
        call.id, "+15551230001", "callback", utcnow(), "America/New_York"
    )
    upd = await repo.update_followup(fu.id, status="placed", attempts=fu.attempts + 1)
    assert upd.status == "placed" and upd.attempts == 1
    await repo.create_alert(call.id, "urgent_help", "needs help")
    await repo.create_alert(call.id, "other", "x")
    assert len(await repo.list_alerts(call.id)) == 2 and len(await repo.list_alerts()) == 2
    assert len(await repo.list_calls()) == 1


async def test_set_transfer_and_outcome(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    c2 = await repo.set_transfer_requested(call.id, "caller asked for a human")
    assert c2.transfer_requested is True and c2.handoff_reason == "caller asked for a human"
    c3 = await repo.set_outcome(call.id, "summary text", {"outcome": "transferred"})
    assert c3.summary == "summary text" and c3.outcome_json == {"outcome": "transferred"}


# --- additional coverage pinning the interfaces ---------------------------


def test_timeutil_helpers():
    now = utcnow()
    assert now.tzinfo is UTC
    naive = datetime(2026, 1, 2, 3, 4, 5)
    assert ensure_utc(naive) == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    other = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=-5)))
    assert ensure_utc(other) == datetime(2026, 1, 2, 8, 4, 5, tzinfo=UTC)


async def test_create_call_defaults_and_null_sids_allowed(repo):
    a = await repo.create_call("inbound", "+15551230001", "+15550100000")
    b = await repo.create_call("inbound", "+15551230001", "+15550100000")
    c = await repo.create_call("outbound", "+15550100000", "+15551230001", twilio_call_sid="")
    assert len({a.id, b.id, c.id}) == 3
    assert len(a.id) == 32
    assert a.twilio_call_sid is None and c.twilio_call_sid is None
    assert a.status == "queued" and a.transfer_requested is False and a.outcome_json is None
    assert a.ended_at is None and a.summary is None and a.handoff_reason is None
    assert a.started_at.tzinfo is UTC and a.created_at.tzinfo is UTC
    assert (await repo.get_call(a.id)).id == a.id
    assert await repo.get_call("missing") is None
    assert await repo.get_call_by_sid("nope") is None


async def test_update_call_status_and_aware_datetimes_roundtrip(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    started = call.started_at
    in_progress = await repo.update_call_status(call.id, "in_progress")
    assert in_progress.status == "in_progress" and in_progress.ended_at is None
    ended = utcnow()
    done = await repo.update_call_status(call.id, "completed", ended_at=ended)
    assert done.status == "completed" and done.ended_at == ended
    assert done.started_at == started and done.started_at.tzinfo is UTC
    assert await repo.update_call_status("missing", "completed") is None
    assert await repo.set_transfer_requested("missing", "x") is None
    assert await repo.set_outcome("missing", "s", {}) is None


async def test_unique_twilio_call_sid_constraint(repo, sessionmaker):
    await repo.create_call("inbound", "+15551230001", "+15550100000", twilio_call_sid="CA-DUP")
    async with sessionmaker() as session:
        session.add(
            Call(
                direction="inbound",
                from_number="+15551230001",
                to_number="+15550100000",
                twilio_call_sid="CA-DUP",
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


async def test_turns_list_empty_and_fields_persisted(repo):
    assert await repo.list_turns("missing") == []
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    t = await repo.add_turn(call.id, "system", "dtmf: 1")
    assert t.id is not None and t.call_id == call.id and t.interrupted is False
    assert t.created_at.tzinfo is UTC
    turns = await repo.list_turns(call.id)
    assert [x.id for x in turns] == [t.id]
    assert turns[0].text == "dtmf: 1"


async def test_upsert_lead_full_fields_unknown_keys_and_none(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    assert await repo.get_lead(call.id) is None
    lead = await repo.upsert_lead(
        call.id,
        {
            "full_name": "Ana",
            "phone": "+15551230001",
            "relationship": "daughter",
            "care_needs": "mobility",
            "state": "FL",
            "zip": "33101",
            "urgency": "medium",
            "consent": True,
            "qualified": False,
            "score": 85,
            "unknown_key": "ignored",
        },
    )
    assert (lead.full_name, lead.phone, lead.relationship) == ("Ana", "+15551230001", "daughter")
    assert (lead.care_needs, lead.state, lead.zip_code) == ("mobility", "FL", "33101")
    assert lead.urgency == "medium" and lead.consent is True
    assert lead.qualified is False and lead.score == 85
    assert lead.created_at.tzinfo is UTC and lead.updated_at.tzinfo is UTC

    updated = await repo.upsert_lead(call.id, {"full_name": "Ana Maria", "zip": None, "bogus": 1})
    assert updated.id == lead.id and updated.full_name == "Ana Maria"
    assert updated.zip_code == "33101" and updated.care_needs == "mobility"
    assert (await repo.get_lead(call.id)).full_name == "Ana Maria"


async def test_upsert_lead_defaults_when_fields_empty(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    lead = await repo.upsert_lead(call.id, {})
    assert lead.urgency == "none" and lead.consent is False
    assert lead.qualified is False and lead.score == 0
    assert lead.full_name is None and lead.phone is None


async def test_lead_unique_per_call_and_find_most_recent_by_phone(repo, sessionmaker):
    c1 = await repo.create_call("inbound", "+15550001111", "+15550100000")
    await repo.upsert_lead(c1.id, {"full_name": "Old", "phone": "+15550001111"})
    c2 = await repo.create_call("inbound", "+15550001111", "+15550100000")
    newest = await repo.upsert_lead(c2.id, {"full_name": "New", "phone": "+15550001111"})

    found = await repo.find_lead_by_phone("+15550001111")
    assert found is not None and found.id == newest.id
    assert await repo.find_lead_by_phone("+19999999999") is None

    async with sessionmaker() as session:
        session.add(Lead(call_id=c1.id, full_name="Duplicate"))
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


async def test_form_answers_scoped_by_call_and_form(repo, sessionmaker):
    c1 = await repo.create_call("inbound", "+15551230001", "+15550100000")
    c2 = await repo.create_call("inbound", "+15551230002", "+15550100000")
    await repo.set_form_answer(c1.id, "form_a", "full_name", "Ana")
    await repo.set_form_answer(c1.id, "form_b", "full_name", "Other")
    await repo.set_form_answer(c2.id, "form_a", "full_name", "Bob")
    assert await repo.get_form_answers(c1.id, "form_a") == {"full_name": "Ana"}
    assert await repo.get_form_answers(c1.id, "form_b") == {"full_name": "Other"}
    assert await repo.get_form_answers(c2.id, "form_a") == {"full_name": "Bob"}
    assert await repo.get_form_answers(c1.id, "missing") == {}

    async with sessionmaker() as session:
        session.add(
            FormAnswer(call_id=c1.id, form_id="form_a", field_key="full_name", answer="Dup")
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


async def test_opt_out_reuses_row_and_enforces_unique_phone(repo, sessionmaker):
    first = await repo.add_opt_out("+15557654321", "asked to stop")
    second = await repo.add_opt_out("+15557654321", "again")
    assert first.id == second.id and second.reason == "asked to stop"
    assert second.created_at.tzinfo is UTC

    async with sessionmaker() as session:
        session.add(OptOut(phone="+15557654321"))
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


async def test_followup_get_and_update_fields(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    due = utcnow() + timedelta(hours=2)
    fu = await repo.create_followup(call.id, "+15551230001", "callback", due, "America/New_York")
    assert fu.status == "scheduled" and fu.attempts == 0 and fu.placed_at is None
    assert fu.timezone == "America/New_York" and fu.due_at == due
    got = await repo.get_followup(fu.id)
    assert got is not None and got.id == fu.id
    assert await repo.get_followup(999999) is None

    new_due = utcnow() + timedelta(hours=5)
    placed = utcnow()
    upd = await repo.update_followup(
        fu.id, status="placed", attempts=2, due_at=new_due, placed_at=placed
    )
    assert upd is not None and upd.status == "placed" and upd.attempts == 2
    assert upd.due_at == new_due and upd.placed_at == placed
    assert await repo.update_followup(999999, status="placed") is None
    with pytest.raises(ValueError):
        await repo.update_followup(fu.id, not_a_column="x")


async def test_alert_status_and_filter_by_call(repo):
    c1 = await repo.create_call("inbound", "+15551230001", "+15550100000")
    c2 = await repo.create_call("inbound", "+15551230002", "+15550100000")
    a1 = await repo.create_alert(c1.id, "urgent_help", "needs help")
    await repo.create_alert(c2.id, "other", "x")
    assert a1.status == "pending" and a1.sent_at is None and a1.created_at.tzinfo is UTC

    sent_at = utcnow()
    upd = await repo.set_alert_status(a1.id, "sent", sent_at=sent_at)
    assert upd is not None and upd.status == "sent" and upd.sent_at == sent_at
    assert await repo.set_alert_status(999999, "sent") is None

    only_c2 = await repo.list_alerts(c2.id)
    assert len(only_c2) == 1 and only_c2[0].call_id == c2.id
    assert len(await repo.list_alerts()) == 2
    assert await repo.list_alerts("missing") == []


async def test_delivery_defaults_update_list_and_unique_key(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    d = await repo.create_delivery(
        call.id, "call.completed", "https://crm.test/hook", {"a": 1}, "key-1"
    )
    assert d.status == "pending" and d.attempts == 0
    assert d.last_status_code is None and d.last_error is None and d.delivered_at is None
    assert d.payload_json == {"a": 1} and d.created_at.tzinfo is UTC

    delivered = utcnow()
    upd = await repo.update_delivery(
        d.id,
        status="sent",
        attempts=1,
        last_status_code=200,
        last_error=None,
        delivered_at=delivered,
    )
    assert upd is not None and upd.status == "sent" and upd.attempts == 1
    assert upd.last_status_code == 200 and upd.delivered_at == delivered

    failed = await repo.update_delivery(
        d.id, status="failed", last_error="boom", last_status_code=None
    )
    assert failed is not None and failed.last_error == "boom" and failed.last_status_code is None
    cleared = await repo.update_delivery(d.id, last_error=None)
    assert cleared is not None and cleared.last_error is None
    assert await repo.update_delivery(999999, status="sent") is None

    assert [x.id for x in await repo.list_deliveries(call.id)] == [d.id]
    assert await repo.list_deliveries("missing") == []

    with pytest.raises(IntegrityError):
        await repo.create_delivery(call.id, "call.completed", "https://crm.test/hook", {}, "key-1")
    await repo.session.rollback()


async def test_list_calls_newest_first_and_limit(repo):
    a = await repo.create_call("inbound", "+15551230001", "+15550100000")
    b = await repo.create_call("inbound", "+15551230002", "+15550100000")
    c = await repo.create_call("outbound", "+15550100000", "+15551230003")
    assert [x.id for x in await repo.list_calls()] == [c.id, b.id, a.id]
    assert [x.id for x in await repo.list_calls(limit=2)] == [c.id, b.id]


async def test_check_db_and_init_db_idempotent(tmp_path):
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'dbcheck.db'}")
    try:
        assert await check_db(engine) is True
        await init_db(engine)
        await init_db(engine)
        assert await check_db(engine) is True
    finally:
        await engine.dispose()

    bad_engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'missing_dir' / 'x.db'}")
    try:
        assert await check_db(bad_engine) is False
    finally:
        await bad_engine.dispose()


def test_lifespan_initializes_db_and_get_session_dependency(settings_factory):
    app = create_app(settings_factory())

    @app.get("/_calls_count")
    async def _calls_count(
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> dict[str, int]:
        return {"count": len(await Repo(session).list_calls())}

    with TestClient(app) as client:
        r = client.get("/_calls_count")
    assert r.status_code == 200
    assert r.json() == {"count": 0}

from collections.abc import AsyncIterator
from datetime import UTC, datetime, time
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from voicepilot import twilio_client as twilio_client_module
from voicepilot.db import init_db, make_engine, make_sessionmaker
from voicepilot.followups import (
    CALLING_END,
    CALLING_START,
    FollowupService,
    is_within_calling_window,
    next_calling_window,
)
from voicepilot.models import FollowUp
from voicepilot.repo import Repo
from voicepilot.twilio_client import FakeTwilioClient, TwilioRestClient

NY = "America/New_York"
PHONE = "+15551230001"


@pytest_asyncio.fixture
async def db_engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'followups.db'}")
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


# --- TCPA window helpers ---------------------------------------------------


def test_calling_window_constants():
    assert CALLING_START == time(8, 0)
    assert CALLING_END == time(21, 0)


def test_calling_window_edges_and_dst():
    cases = [
        (datetime(2026, 1, 14, 14, 0, tzinfo=UTC), True),  # 09:00 EST
        (datetime(2026, 1, 14, 2, 0, tzinfo=UTC), False),  # 21:00 EST on Jan 13
        (datetime(2026, 1, 14, 12, 59, tzinfo=UTC), False),  # 07:59 EST
        (datetime(2026, 1, 15, 1, 59, tzinfo=UTC), True),  # 20:59 EST
        (datetime(2026, 7, 15, 11, 30, tzinfo=UTC), False),  # 07:30 EDT
        (datetime(2026, 7, 15, 12, 30, tzinfo=UTC), True),  # 08:30 EDT
        (datetime(2026, 1, 14, 13, 0, tzinfo=UTC), True),  # 08:00 EST inclusive
        (datetime(2026, 1, 15, 2, 0, tzinfo=UTC), False),  # 21:00 EST exclusive
        (datetime(2026, 7, 15, 12, 0, tzinfo=UTC), True),  # 08:00 EDT inclusive
        (datetime(2026, 7, 16, 1, 0, tzinfo=UTC), False),  # 21:00 EDT exclusive
        (datetime(2026, 1, 14, 5, 0, tzinfo=UTC), False),  # 00:00 EST
    ]
    for dt, expected in cases:
        assert is_within_calling_window(dt, NY) is expected, dt


def test_calling_window_in_other_timezone():
    la = "America/Los_Angeles"
    assert is_within_calling_window(datetime(2026, 1, 14, 16, 0, tzinfo=UTC), la) is True
    assert is_within_calling_window(datetime(2026, 1, 14, 15, 59, tzinfo=UTC), la) is False
    assert is_within_calling_window(datetime(2026, 1, 15, 5, 0, tzinfo=UTC), la) is False
    assert is_within_calling_window(datetime(2026, 1, 15, 4, 59, tzinfo=UTC), la) is True


def test_next_calling_window_moves_forward():
    cases = [
        # 22:00 EST on Jan 13 -> 08:00 EST on Jan 14 = 13:00 UTC
        (datetime(2026, 1, 14, 3, 0, tzinfo=UTC), datetime(2026, 1, 14, 13, 0, tzinfo=UTC)),
        # 06:00 EST -> same day 08:00 EST = 13:00 UTC
        (datetime(2026, 1, 14, 11, 0, tzinfo=UTC), datetime(2026, 1, 14, 13, 0, tzinfo=UTC)),
        # already inside the window -> same instant
        (datetime(2026, 1, 14, 15, 0, tzinfo=UTC), datetime(2026, 1, 14, 15, 0, tzinfo=UTC)),
        # exactly 21:00 EST -> tomorrow 08:00 EST
        (datetime(2026, 1, 14, 2, 0, tzinfo=UTC), datetime(2026, 1, 14, 13, 0, tzinfo=UTC)),
        # exactly 08:00 EST -> unchanged
        (datetime(2026, 1, 14, 13, 0, tzinfo=UTC), datetime(2026, 1, 14, 13, 0, tzinfo=UTC)),
        # DST: 07:00 EDT on Jul 15 -> 08:00 EDT = 12:00 UTC
        (datetime(2026, 7, 15, 11, 0, tzinfo=UTC), datetime(2026, 7, 15, 12, 0, tzinfo=UTC)),
        # DST: 21:30 EDT on Jul 15 -> 08:00 EDT on Jul 16 = 12:00 UTC
        (datetime(2026, 7, 16, 1, 30, tzinfo=UTC), datetime(2026, 7, 16, 12, 0, tzinfo=UTC)),
        # Spring-forward day: 01:30 EST on Mar 8 -> 08:00 EDT = 12:00 UTC
        (datetime(2026, 3, 8, 6, 30, tzinfo=UTC), datetime(2026, 3, 8, 12, 0, tzinfo=UTC)),
        # Fall-back day: 00:30 EDT on Nov 1 -> 08:00 EST = 13:00 UTC
        (datetime(2026, 11, 1, 4, 30, tzinfo=UTC), datetime(2026, 11, 1, 13, 0, tzinfo=UTC)),
    ]
    for dt, expected in cases:
        result = next_calling_window(dt, NY)
        assert result == expected, dt
        assert result.tzinfo is UTC

    # Other timezone: 21:00 PST on Jan 13 -> 08:00 PST on Jan 14 = 16:00 UTC
    assert next_calling_window(datetime(2026, 1, 14, 5, 0, tzinfo=UTC), "America/Los_Angeles") == (
        datetime(2026, 1, 14, 16, 0, tzinfo=UTC)
    )


# --- FollowupService -------------------------------------------------------


async def test_schedule_respects_opt_out_and_window(repo, settings_factory):
    service = FollowupService(repo, settings_factory(), FakeTwilioClient())
    call = await repo.create_call("inbound", PHONE, "+15550100000")
    due = datetime(2026, 1, 14, 3, 0, tzinfo=UTC)

    fu = await service.schedule(call.id, PHONE, "callback requested", due_at=due)
    assert fu is not None
    assert fu.id is not None
    assert fu.call_id == call.id
    assert fu.phone == PHONE
    assert fu.reason == "callback requested"
    assert fu.due_at == datetime(2026, 1, 14, 13, 0, tzinfo=UTC)
    assert fu.status == "scheduled"
    assert fu.timezone == NY
    assert fu.attempts == 0
    assert fu.placed_at is None

    # Explicit timezone argument and naive due_at normalization.
    fu_la = await service.schedule(
        call.id,
        "+15551230002",
        "west coast",
        due_at=datetime(2026, 1, 14, 5, 0, tzinfo=UTC),
        tz="America/Los_Angeles",
    )
    assert fu_la is not None
    assert fu_la.timezone == "America/Los_Angeles"
    assert fu_la.due_at == datetime(2026, 1, 14, 16, 0, tzinfo=UTC)

    fu_naive = await service.schedule(
        call.id, "+15551230003", "naive", due_at=datetime(2026, 1, 14, 3, 0)
    )
    assert fu_naive is not None
    assert fu_naive.due_at == datetime(2026, 1, 14, 13, 0, tzinfo=UTC)

    opted_out = "+15557654321"
    await repo.add_opt_out(opted_out, "asked to stop")
    assert await service.schedule(call.id, opted_out, "callback", due_at=due) is None
    rows = (await repo.session.execute(select(FollowUp))).scalars().all()
    assert sorted(row.id for row in rows) == sorted([fu.id, fu_la.id, fu_naive.id])


async def test_schedule_defaults_due_24h_and_default_timezone(repo, settings_factory, monkeypatch):
    service = FollowupService(repo, settings_factory(), FakeTwilioClient())
    call = await repo.create_call("inbound", PHONE, "+15550100000")

    # 10:00 EST + 24h = 10:00 EST next day (inside window, unchanged).
    inside_now = datetime(2026, 1, 13, 15, 0, tzinfo=UTC)
    monkeypatch.setattr("voicepilot.followups.utcnow", lambda: inside_now)
    fu = await service.schedule(call.id, PHONE, "callback")
    assert fu is not None
    assert fu.due_at == datetime(2026, 1, 14, 15, 0, tzinfo=UTC)
    assert fu.timezone == NY

    # 21:30 EST + 24h = 21:30 EST next day (outside window) -> 08:00 EST after.
    outside_now = datetime(2026, 1, 14, 2, 30, tzinfo=UTC)
    monkeypatch.setattr("voicepilot.followups.utcnow", lambda: outside_now)
    fu2 = await service.schedule(call.id, PHONE, "callback")
    assert fu2 is not None
    assert fu2.due_at == datetime(2026, 1, 15, 13, 0, tzinfo=UTC)


async def test_place_within_window_calls_twilio_and_marks_placed(
    repo, settings_factory, monkeypatch
):
    settings = settings_factory()
    fake = FakeTwilioClient()
    service = FollowupService(repo, settings, fake)
    call = await repo.create_call("inbound", PHONE, "+15550100000")
    due = datetime(2026, 1, 14, 15, 0, tzinfo=UTC)  # 10:00 EST
    fu = await repo.create_followup(call.id, PHONE, "callback", due, NY)
    now = datetime(2026, 1, 14, 15, 0, tzinfo=UTC)  # 10:00 EST, inside the window
    monkeypatch.setattr("voicepilot.followups.utcnow", lambda: now)

    placed = await service.place(fu.id)

    assert placed.status == "placed"
    assert placed.attempts == 1
    assert placed.placed_at is not None
    assert placed.placed_at == now
    assert placed.placed_at.tzinfo is UTC
    assert placed.due_at == due
    assert len(fake.calls) == 1
    sent = fake.calls[0]
    assert sent["to"] == PHONE
    assert sent["from_"] == settings.twilio_from_number
    assert "/webhooks/twilio/voice?followup_id=" + str(fu.id) in sent["answer_url"]
    assert sent["answer_url"] == (
        f"{settings.public_base_url}/webhooks/twilio/voice?followup_id={fu.id}"
    )
    assert sent["status_callback_url"] == (f"{settings.public_base_url}/webhooks/twilio/status")

    # Placing again is a no-op: a placed follow-up is never re-dialed.
    again = await service.place(fu.id)
    assert again.status == "placed"
    assert again.attempts == 1
    assert len(fake.calls) == 1


@pytest.mark.parametrize(
    ("now_outside", "expected_due"),
    [
        # 22:00 EST on Jan 13 -> 08:00 EST on Jan 14 = 13:00 UTC
        (datetime(2026, 1, 14, 3, 0, tzinfo=UTC), datetime(2026, 1, 14, 13, 0, tzinfo=UTC)),
        # 06:00 EST on Jan 14 -> 08:00 EST same day = 13:00 UTC
        (datetime(2026, 1, 14, 11, 0, tzinfo=UTC), datetime(2026, 1, 14, 13, 0, tzinfo=UTC)),
        # 21:30 EDT on Jul 15 -> 08:00 EDT on Jul 16 = 12:00 UTC
        (datetime(2026, 7, 16, 1, 30, tzinfo=UTC), datetime(2026, 7, 16, 12, 0, tzinfo=UTC)),
    ],
)
async def test_place_outside_window_defers_to_next_window(
    repo, settings_factory, monkeypatch, now_outside, expected_due
):
    settings = settings_factory()
    fake = FakeTwilioClient()
    service = FollowupService(repo, settings, fake)
    call = await repo.create_call("inbound", PHONE, "+15550100000")
    # Stored due_at is inside the window (as schedule() always stores it): the
    # window check must use the current time, not due_at.
    in_window_due = datetime(2026, 1, 14, 15, 0, tzinfo=UTC)
    fu = await repo.create_followup(call.id, PHONE, "callback", in_window_due, NY)
    monkeypatch.setattr("voicepilot.followups.utcnow", lambda: now_outside)

    deferred = await service.place(fu.id)
    assert deferred.status == "scheduled"
    assert deferred.due_at == expected_due
    assert deferred.attempts == 0
    assert deferred.placed_at is None
    assert fake.calls == []

    # Once the calling window opens, the same follow-up is placed.
    monkeypatch.setattr("voicepilot.followups.utcnow", lambda: expected_due)
    placed = await service.place(fu.id)
    assert placed.status == "placed"
    assert placed.attempts == 1
    assert placed.placed_at == expected_due
    assert placed.due_at == expected_due
    assert len(fake.calls) == 1


async def test_place_outside_window_reschedules_and_opted_out_skips(
    repo, settings_factory, monkeypatch
):
    settings = settings_factory()
    fake = FakeTwilioClient()
    service = FollowupService(repo, settings, fake)
    call = await repo.create_call("inbound", PHONE, "+15550100000")
    in_window = datetime(2026, 1, 14, 15, 0, tzinfo=UTC)
    outside = datetime(2026, 1, 14, 3, 0, tzinfo=UTC)  # 22:00 EST on Jan 13
    monkeypatch.setattr("voicepilot.followups.utcnow", lambda: outside)

    # due_at forced outside the window (brief case) -> rescheduled, no call.
    fu = await repo.create_followup(call.id, PHONE, "callback", in_window, NY)
    await repo.update_followup(fu.id, due_at=outside)
    rescheduled = await service.place(fu.id)
    assert rescheduled.status == "scheduled"
    assert rescheduled.due_at == datetime(2026, 1, 14, 13, 0, tzinfo=UTC)
    assert rescheduled.attempts == 0
    assert rescheduled.placed_at is None
    assert fake.calls == []

    # Opt-out -> skipped even while outside the calling window.
    opted_out = "+15557654321"
    await repo.add_opt_out(opted_out, "asked to stop")
    fu2 = await repo.create_followup(call.id, opted_out, "callback", in_window, NY)
    skipped = await service.place(fu2.id)
    assert skipped.status == "skipped"
    assert skipped.attempts == 0
    assert skipped.placed_at is None
    assert skipped.due_at == in_window
    assert fake.calls == []

    # Opt-out still wins inside the calling window.
    monkeypatch.setattr("voicepilot.followups.utcnow", lambda: in_window)
    fu3 = await repo.create_followup(call.id, opted_out, "callback", in_window, NY)
    skipped3 = await service.place(fu3.id)
    assert skipped3.status == "skipped"
    assert skipped3.attempts == 0
    assert skipped3.due_at == in_window
    assert fake.calls == []


async def test_schedule_normalizes_phone_to_e164(repo, settings_factory):
    service = FollowupService(repo, settings_factory(), FakeTwilioClient())
    call = await repo.create_call("inbound", PHONE, "+15550100000")
    due = datetime(2026, 1, 14, 15, 0, tzinfo=UTC)  # 10:00 EST
    fu = await service.schedule(call.id, "(305) 555-0123", "callback", due_at=due)
    assert fu is not None
    assert fu.phone == "+13055550123"
    assert await service.schedule(call.id, "abc", "bad", due_at=due) is None
    assert await service.schedule(call.id, "", "empty", due_at=due) is None
    assert await service.schedule(call.id, "123", "short", due_at=due) is None


async def test_opt_out_stored_as_e164_blocks_formatted_number(repo, settings_factory):
    service = FollowupService(repo, settings_factory(), FakeTwilioClient())
    call = await repo.create_call("inbound", PHONE, "+15550100000")
    due = datetime(2026, 1, 14, 15, 0, tzinfo=UTC)
    await repo.add_opt_out("+13055550123", "asked to stop")
    assert await service.schedule(call.id, "(305) 555-0123", "callback", due_at=due) is None
    assert await service.schedule(call.id, "3055550123", "callback", due_at=due) is None
    rows = (await repo.session.execute(select(FollowUp))).scalars().all()
    assert rows == []


async def test_place_normalizes_phone_before_dialing_and_skips_invalid(
    repo, settings_factory, monkeypatch
):
    settings = settings_factory()
    fake = FakeTwilioClient()
    service = FollowupService(repo, settings, fake)
    call = await repo.create_call("inbound", PHONE, "+15550100000")
    due = datetime(2026, 1, 14, 15, 0, tzinfo=UTC)  # 10:00 EST
    now = datetime(2026, 1, 14, 15, 0, tzinfo=UTC)
    monkeypatch.setattr("voicepilot.followups.utcnow", lambda: now)

    formatted = await repo.create_followup(call.id, "(305) 555-0123", "callback", due, NY)
    placed = await service.place(formatted.id)
    assert placed.status == "placed"
    assert placed.attempts == 1
    assert fake.calls[0]["to"] == "+13055550123"

    invalid = await repo.create_followup(call.id, "not-a-phone", "callback", due, NY)
    skipped = await service.place(invalid.id)
    assert skipped.status == "skipped"
    assert skipped.attempts == 0
    assert len(fake.calls) == 1


async def test_place_unknown_followup_raises_lookup_error(repo, settings_factory):
    service = FollowupService(repo, settings_factory(), FakeTwilioClient())
    with pytest.raises(LookupError):
        await service.place(999999)


async def test_place_with_sessionmaker_opens_a_session_per_operation(
    sessionmaker, repo, settings_factory, monkeypatch
):
    fake = FakeTwilioClient()
    service = FollowupService(sessionmaker, settings_factory(), fake)
    call = await repo.create_call("inbound", PHONE, "+15550100000")

    # 22:00 EST is outside the window -> stored due_at moves to 08:00 EST (13:00 UTC).
    fu = await service.schedule(
        call.id, PHONE, "callback", due_at=datetime(2026, 1, 14, 3, 0, tzinfo=UTC)
    )
    assert fu is not None
    assert fu.due_at == datetime(2026, 1, 14, 13, 0, tzinfo=UTC)

    # At 08:00 EST (13:00 UTC) the window is open and the follow-up is placed.
    now = datetime(2026, 1, 14, 13, 0, tzinfo=UTC)
    monkeypatch.setattr("voicepilot.followups.utcnow", lambda: now)
    placed = await service.place(fu.id)
    assert placed.status == "placed"
    assert placed.attempts == 1
    assert placed.placed_at == now
    assert len(fake.calls) == 1

    async with sessionmaker() as session:
        stored = await Repo(session).get_followup(fu.id)
        assert stored is not None
        assert stored.status == "placed"
        assert stored.attempts == 1


# --- Twilio clients --------------------------------------------------------


async def test_fake_twilio_client_records_calls_and_sids():
    fake = FakeTwilioClient()
    sid1 = await fake.start_call("+15551230001", "+15550100000", "https://a/voice", "https://a/s")
    sid2 = await fake.start_call("+15551230002", "+15550100000", "https://b/voice", "https://b/s")
    assert sid1 == f"CA{1:032d}"
    assert sid2 == f"CA{2:032d}"
    assert fake.calls == [
        {
            "to": "+15551230001",
            "from_": "+15550100000",
            "answer_url": "https://a/voice",
            "status_callback_url": "https://a/s",
        },
        {
            "to": "+15551230002",
            "from_": "+15550100000",
            "answer_url": "https://b/voice",
            "status_callback_url": "https://b/s",
        },
    ]


async def test_twilio_rest_client_is_lazy_and_calls_sdk_in_thread(monkeypatch):
    created: list[Any] = []

    class _FakeCall:
        sid = "CA-rest-1"

    class _FakeCalls:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def create(self, **kwargs: Any) -> _FakeCall:
            self.kwargs = kwargs
            return _FakeCall()

    class _FakeSdk:
        def __init__(self, account_sid: str, auth_token: str) -> None:
            self.creds = (account_sid, auth_token)
            self.calls = _FakeCalls()
            created.append(self)

    monkeypatch.setattr(twilio_client_module, "TwilioSdkClient", _FakeSdk)
    client = TwilioRestClient("AC123", "secret-token")
    assert created == []  # SDK client is created lazily on first call.

    sid = await client.start_call(
        "+15551230001", "+15550100000", "https://a/voice", "https://a/status"
    )
    assert sid == "CA-rest-1"
    assert len(created) == 1
    sdk = created[0]
    assert sdk.creds == ("AC123", "secret-token")
    assert sdk.calls.kwargs == {
        "to": "+15551230001",
        "from_": "+15550100000",
        "url": "https://a/voice",
        "status_callback": "https://a/status",
    }

    await client.start_call("+15551230002", "+15550100000", "https://a/voice", "https://a/status")
    assert len(created) == 1  # SDK client is reused.
    assert sdk.calls.kwargs["to"] == "+15551230002"

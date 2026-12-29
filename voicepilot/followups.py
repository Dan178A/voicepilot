"""Outbound follow-up scheduling honoring TCPA calling windows and opt-outs (spec §9)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voicepilot.config import Settings
from voicepilot.models import FollowUp
from voicepilot.phone import normalize_phone
from voicepilot.repo import Repo
from voicepilot.timeutil import ensure_utc, utcnow
from voicepilot.twilio_client import TwilioClient

CALLING_START = time(8, 0)
CALLING_END = time(21, 0)
DEFAULT_FOLLOWUP_DELAY = timedelta(hours=24)


def is_within_calling_window(dt_utc: datetime, tz: str) -> bool:
    """True when ``dt_utc`` falls in [08:00, 21:00) local time in ``tz``."""
    local_time = ensure_utc(dt_utc).astimezone(ZoneInfo(tz)).time()
    return CALLING_START <= local_time < CALLING_END


def next_calling_window(dt_utc: datetime, tz: str) -> datetime:
    """Return the earliest UTC instant at or after ``dt_utc`` inside the calling window."""
    reference = ensure_utc(dt_utc)
    local = reference.astimezone(ZoneInfo(tz))
    if CALLING_START <= local.time() < CALLING_END:
        return reference
    if local.time() < CALLING_START:
        start = datetime.combine(local.date(), CALLING_START, tzinfo=local.tzinfo)
    else:
        start = datetime.combine(
            local.date() + timedelta(days=1), CALLING_START, tzinfo=local.tzinfo
        )
    return start.astimezone(UTC)


class FollowupService:
    """Schedules and places outbound follow-up calls respecting TCPA and opt-outs.

    ``repo`` may be either a ready ``Repo`` (tests, single-session callers) or an
    ``async_sessionmaker``: in the latter case every operation opens its own session.
    """

    def __init__(
        self,
        repo: Repo | async_sessionmaker[AsyncSession],
        settings: Settings,
        twilio_client: TwilioClient,
    ) -> None:
        self._fixed_repo: Repo | None = None
        self._sessionmaker: async_sessionmaker[AsyncSession] | None = None
        if isinstance(repo, Repo):
            self._fixed_repo = repo
        else:
            self._sessionmaker = repo
        self.settings = settings
        self.twilio_client = twilio_client

    @asynccontextmanager
    async def _repo(self) -> AsyncIterator[Repo]:
        if self._fixed_repo is not None:
            yield self._fixed_repo
            return
        if self._sessionmaker is None:
            raise RuntimeError("FollowupService is not bound to a repository")
        async with self._sessionmaker() as session:
            yield Repo(session)

    async def schedule(
        self,
        call_id: str,
        phone: str,
        reason: str,
        due_at: datetime | None = None,
        tz: str | None = None,
    ) -> FollowUp | None:
        """Create a scheduled follow-up, or return ``None`` if the phone opted out."""
        normalized = normalize_phone(phone)
        if normalized is None:
            return None
        due = ensure_utc(due_at) if due_at is not None else utcnow() + DEFAULT_FOLLOWUP_DELAY
        zone = tz or self.settings.default_timezone
        async with self._repo() as repo:
            if await repo.is_opted_out(normalized):
                return None
            due = next_calling_window(due, zone)
            return await repo.create_followup(call_id, normalized, reason, due, zone)

    async def place(self, followup_id: int) -> FollowUp:
        """Place a due follow-up now, or defer it to the next calling window."""
        async with self._repo() as repo:
            followup = await repo.get_followup(followup_id)
            if followup is None:
                raise LookupError(f"followup not found: {followup_id}")
            if followup.status != "scheduled":
                # Already placed/skipped: placing is not a re-dial.
                return followup

            phone = normalize_phone(followup.phone)
            if phone is None:
                skipped = await repo.update_followup(followup_id, status="skipped")
                assert skipped is not None
                return skipped

            if await repo.is_opted_out(phone):
                skipped = await repo.update_followup(followup_id, status="skipped")
                assert skipped is not None
                return skipped

            # TCPA: the calling window applies to the actual moment of dialing,
            # not to the stored due_at. A late/out-of-order placement is deferred.
            now = utcnow()
            if not is_within_calling_window(now, followup.timezone):
                deferred = await repo.update_followup(
                    followup_id,
                    due_at=next_calling_window(now, followup.timezone),
                    status="scheduled",
                )
                assert deferred is not None
                return deferred

            base = self.settings.public_base_url
            await self.twilio_client.start_call(
                to=phone,
                from_=self.settings.twilio_from_number,
                answer_url=f"{base}/webhooks/twilio/voice?followup_id={followup.id}",
                status_callback_url=f"{base}/webhooks/twilio/status",
            )
            placed = await repo.update_followup(
                followup_id,
                status="placed",
                attempts=followup.attempts + 1,
                placed_at=now,
            )
            assert placed is not None
            return placed

"""Repository layer: persistence operations over an async SQLAlchemy session."""

import json
from datetime import datetime
from typing import Any, cast

from sqlalchemy import String, null, select, update
from sqlalchemy import cast as sql_cast
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from voicepilot.models import (
    Alert,
    Call,
    FollowUp,
    FormAnswer,
    Lead,
    OptOut,
    Turn,
    WebhookDelivery,
)
from voicepilot.phone import normalize_phone
from voicepilot.timeutil import utcnow

# Tool argument keys accepted by ``upsert_lead`` mapped to Lead columns.
LEAD_FIELD_MAP: dict[str, str] = {
    "full_name": "full_name",
    "phone": "phone",
    "relationship": "relationship",
    "care_needs": "care_needs",
    "state": "state",
    "zip": "zip_code",
    "urgency": "urgency",
    "consent": "consent",
    "qualified": "qualified",
    "score": "score",
}

FOLLOWUP_UPDATABLE = frozenset(
    {"phone", "reason", "timezone", "due_at", "status", "attempts", "placed_at"}
)
DELIVERY_UPDATABLE = frozenset(
    {
        "event",
        "url",
        "payload_json",
        "status",
        "attempts",
        "last_status_code",
        "last_error",
        "delivered_at",
    }
)
# Marker written to ``calls.outcome_json`` while a finalization is in progress.
FINALIZATION_PENDING: dict[str, Any] = {"_pending": True}


def _phone_key(phone: str) -> str:
    """Canonical E.164 form, falling back to the raw stripped string when invalid."""
    return normalize_phone(phone) or phone.strip()


class Repo:
    """Async data access object; every mutating method commits before returning."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def rollback(self) -> None:
        """Roll back the session so it is usable again after a failed flush/commit."""
        await self.session.rollback()

    # --- calls ------------------------------------------------------------

    async def create_call(
        self,
        direction: str,
        from_number: str,
        to_number: str,
        twilio_call_sid: str | None = None,
    ) -> Call:
        """Create a queued call, or return the existing one for a known CallSid."""
        sid = twilio_call_sid or None
        if sid is not None:
            existing = await self.get_call_by_sid(sid)
            if existing is not None:
                return existing
        now = utcnow()
        call = Call(
            direction=direction,
            from_number=from_number,
            to_number=to_number,
            twilio_call_sid=sid,
            status="queued",
            started_at=now,
            created_at=now,
        )
        self.session.add(call)
        await self.session.commit()
        await self.session.refresh(call)
        return call

    async def get_call(self, call_id: str) -> Call | None:
        return await self.session.get(Call, call_id)

    async def get_call_by_sid(self, sid: str) -> Call | None:
        result = await self.session.execute(select(Call).where(Call.twilio_call_sid == sid))
        return result.scalar_one_or_none()

    async def update_call_status(
        self, call_id: str, status: str, ended_at: datetime | None = None
    ) -> Call | None:
        call = await self.get_call(call_id)
        if call is None:
            return None
        call.status = status
        if ended_at is not None:
            call.ended_at = ended_at
        await self.session.commit()
        await self.session.refresh(call)
        return call

    async def set_transfer_requested(self, call_id: str, reason: str) -> Call | None:
        call = await self.get_call(call_id)
        if call is None:
            return None
        call.transfer_requested = True
        call.handoff_reason = reason
        await self.session.commit()
        await self.session.refresh(call)
        return call

    async def claim_finalization(self, call_id: str) -> bool:
        """Atomically claim the right to finalize ``call_id``.

        Sets the pending marker in ``outcome_json`` only when it is still NULL and
        returns ``True`` iff this caller updated the row. Concurrent finalizers
        (relay ``end`` vs the Twilio ``/status`` callback) race on this single
        conditional UPDATE, so exactly one of them wins.
        """
        result = cast(
            CursorResult[Any],
            await self.session.execute(
                update(Call)
                .where(Call.id == call_id, Call.outcome_json.is_(None))
                .values(outcome_json=FINALIZATION_PENDING)
                .execution_options(synchronize_session=False)
            ),
        )
        await self.session.commit()
        return result.rowcount == 1

    async def release_finalization(self, call_id: str) -> None:
        """Clear the pending marker iff this finalizer still owns the claim.

        ``UPDATE calls SET outcome_json = NULL WHERE id = :id AND outcome_json =
        :marker``: an outcome already stored is never touched. The JSON marker
        is compared through its serialized text so the conditional UPDATE works
        on SQLite and PostgreSQL alike (PostgreSQL's ``json`` type has no ``=``).
        """
        marker = json.dumps(FINALIZATION_PENDING)
        await self.session.execute(
            update(Call)
            .where(Call.id == call_id, sql_cast(Call.outcome_json, String) == marker)
            # SQL NULL, not JSON ``null`` (JSON columns persist None as JSON by default).
            .values(outcome_json=null())
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()

    async def set_outcome(self, call_id: str, summary: str, outcome: dict[str, Any]) -> Call | None:
        call = await self.get_call(call_id)
        if call is None:
            return None
        call.summary = summary
        call.outcome_json = dict(outcome)
        await self.session.commit()
        await self.session.refresh(call)
        return call

    async def list_calls(self, limit: int = 50) -> list[Call]:
        """List calls, most recent first."""
        result = await self.session.execute(
            select(Call).order_by(Call.created_at.desc(), Call.id.desc()).limit(limit)
        )
        return list(result.scalars().all())

    # --- turns ------------------------------------------------------------

    async def add_turn(self, call_id: str, role: str, text: str, interrupted: bool = False) -> Turn:
        turn = Turn(
            call_id=call_id,
            role=role,
            text=text,
            interrupted=interrupted,
            created_at=utcnow(),
        )
        self.session.add(turn)
        await self.session.commit()
        await self.session.refresh(turn)
        return turn

    async def list_turns(self, call_id: str) -> list[Turn]:
        result = await self.session.execute(
            select(Turn).where(Turn.call_id == call_id).order_by(Turn.id.asc())
        )
        return list(result.scalars().all())

    # --- leads ------------------------------------------------------------

    async def upsert_lead(self, call_id: str, fields: dict[str, Any]) -> Lead:
        """Create or update the single lead attached to a call.

        Unknown keys and ``None`` values are ignored so partial updates never
        erase data collected earlier in the call.
        """
        lead = await self.get_lead(call_id)
        now = utcnow()
        if lead is None:
            lead = Lead(
                call_id=call_id,
                urgency="none",
                consent=False,
                qualified=False,
                score=0,
                created_at=now,
                updated_at=now,
            )
            self.session.add(lead)
        for key, value in fields.items():
            attr = LEAD_FIELD_MAP.get(key)
            if attr is None or value is None:
                continue
            if attr == "phone" and isinstance(value, str):
                # Normalize valid numbers to E.164; keep invalid input untouched.
                value = normalize_phone(value) or value
            setattr(lead, attr, value)
        lead.updated_at = now
        await self.session.commit()
        await self.session.refresh(lead)
        return lead

    async def get_lead(self, call_id: str) -> Lead | None:
        result = await self.session.execute(select(Lead).where(Lead.call_id == call_id))
        return result.scalar_one_or_none()

    async def find_lead_by_phone(self, phone: str) -> Lead | None:
        """Return the most recently created lead with this phone number."""
        result = await self.session.execute(
            select(Lead)
            .where(Lead.phone == _phone_key(phone))
            .order_by(Lead.created_at.desc(), Lead.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def list_leads(self) -> list[Lead]:
        result = await self.session.execute(select(Lead).order_by(Lead.id.asc()))
        return list(result.scalars().all())

    # --- form answers -----------------------------------------------------

    async def set_form_answer(
        self, call_id: str, form_id: str, field_key: str, answer: str
    ) -> FormAnswer:
        """Insert or update the answer for (call_id, form_id, field_key)."""
        result = await self.session.execute(
            select(FormAnswer).where(
                FormAnswer.call_id == call_id,
                FormAnswer.form_id == form_id,
                FormAnswer.field_key == field_key,
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            row = FormAnswer(
                call_id=call_id,
                form_id=form_id,
                field_key=field_key,
                answer=answer,
                created_at=utcnow(),
            )
            self.session.add(row)
        else:
            row.answer = answer
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def get_form_answers(self, call_id: str, form_id: str) -> dict[str, str]:
        result = await self.session.execute(
            select(FormAnswer)
            .where(FormAnswer.call_id == call_id, FormAnswer.form_id == form_id)
            .order_by(FormAnswer.id.asc())
        )
        return {row.field_key: row.answer for row in result.scalars().all()}

    async def list_form_answers(self, call_id: str) -> list[FormAnswer]:
        """All form answers for a call, across every form, in insertion order."""
        result = await self.session.execute(
            select(FormAnswer).where(FormAnswer.call_id == call_id).order_by(FormAnswer.id.asc())
        )
        return list(result.scalars().all())

    # --- followups --------------------------------------------------------

    async def create_followup(
        self,
        call_id: str,
        phone: str,
        reason: str,
        due_at: datetime,
        timezone: str,
    ) -> FollowUp:
        followup = FollowUp(
            call_id=call_id,
            phone=phone,
            reason=reason,
            timezone=timezone,
            due_at=due_at,
            status="scheduled",
            attempts=0,
            created_at=utcnow(),
        )
        self.session.add(followup)
        await self.session.commit()
        await self.session.refresh(followup)
        return followup

    async def get_followup(self, followup_id: int) -> FollowUp | None:
        return await self.session.get(FollowUp, followup_id)

    async def list_followups(self, call_id: str) -> list[FollowUp]:
        result = await self.session.execute(
            select(FollowUp).where(FollowUp.call_id == call_id).order_by(FollowUp.id.asc())
        )
        return list(result.scalars().all())

    async def update_followup(self, followup_id: int, **fields: Any) -> FollowUp | None:
        followup = await self.get_followup(followup_id)
        if followup is None:
            return None
        unknown = set(fields) - FOLLOWUP_UPDATABLE
        if unknown:
            raise ValueError(f"unknown followup field(s): {', '.join(sorted(unknown))}")
        for key, value in fields.items():
            setattr(followup, key, value)
        await self.session.commit()
        await self.session.refresh(followup)
        return followup

    # --- alerts -----------------------------------------------------------

    async def create_alert(self, call_id: str, kind: str, message: str) -> Alert:
        alert = Alert(
            call_id=call_id,
            kind=kind,
            message=message,
            status="pending",
            created_at=utcnow(),
        )
        self.session.add(alert)
        await self.session.commit()
        await self.session.refresh(alert)
        return alert

    async def set_alert_status(
        self, alert_id: int, status: str, sent_at: datetime | None = None
    ) -> Alert | None:
        alert = await self.session.get(Alert, alert_id)
        if alert is None:
            return None
        alert.status = status
        if sent_at is not None:
            alert.sent_at = sent_at
        await self.session.commit()
        await self.session.refresh(alert)
        return alert

    async def list_alerts(self, call_id: str | None = None) -> list[Alert]:
        stmt = select(Alert).order_by(Alert.id.asc())
        if call_id is not None:
            stmt = stmt.where(Alert.call_id == call_id)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    # --- opt-outs ---------------------------------------------------------

    async def is_opted_out(self, phone: str) -> bool:
        result = await self.session.execute(
            select(OptOut.id).where(OptOut.phone == _phone_key(phone)).limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def add_opt_out(self, phone: str, reason: str = "") -> OptOut:
        """Record an opt-out; repeated calls return the existing row."""
        key = _phone_key(phone)
        result = await self.session.execute(select(OptOut).where(OptOut.phone == key))
        existing = result.scalar_one_or_none()
        if existing is not None:
            return existing
        opt_out = OptOut(phone=key, reason=reason, created_at=utcnow())
        self.session.add(opt_out)
        await self.session.commit()
        await self.session.refresh(opt_out)
        return opt_out

    # --- webhook deliveries -----------------------------------------------

    async def create_delivery(
        self,
        call_id: str,
        event: str,
        url: str,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> WebhookDelivery:
        delivery = WebhookDelivery(
            call_id=call_id,
            event=event,
            url=url,
            payload_json=payload,
            idempotency_key=idempotency_key,
            status="pending",
            attempts=0,
            created_at=utcnow(),
        )
        self.session.add(delivery)
        await self.session.commit()
        await self.session.refresh(delivery)
        return delivery

    async def get_delivery_by_key(self, key: str) -> WebhookDelivery | None:
        result = await self.session.execute(
            select(WebhookDelivery).where(WebhookDelivery.idempotency_key == key)
        )
        return result.scalar_one_or_none()

    async def update_delivery(self, delivery_id: int, **fields: Any) -> WebhookDelivery | None:
        delivery = await self.session.get(WebhookDelivery, delivery_id)
        if delivery is None:
            return None
        unknown = set(fields) - DELIVERY_UPDATABLE
        if unknown:
            raise ValueError(f"unknown delivery field(s): {', '.join(sorted(unknown))}")
        for key, value in fields.items():
            setattr(delivery, key, value)
        await self.session.commit()
        await self.session.refresh(delivery)
        return delivery

    async def list_deliveries(self, call_id: str) -> list[WebhookDelivery]:
        result = await self.session.execute(
            select(WebhookDelivery)
            .where(WebhookDelivery.call_id == call_id)
            .order_by(WebhookDelivery.id.asc())
        )
        return list(result.scalars().all())

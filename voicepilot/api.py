"""Admin HTTP API: masked call list, call detail, leads and alerts (spec §5)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from voicepilot.models import Alert, Call, FollowUp, Lead, Turn
from voicepilot.repo import FINALIZATION_PENDING, Repo
from voicepilot.security import require_api_key
from voicepilot.timeutil import ensure_utc

DEFAULT_CALL_LIMIT = 50
MIN_CALL_LIMIT = 1
MAX_CALL_LIMIT = 200

router = APIRouter(prefix="/api", dependencies=[Depends(require_api_key)])


def mask_phone(phone: str) -> str:
    """Keep only the last four digits: ``"+15551230001"`` becomes ``"***0001"``."""
    return "***" + phone[-4:] if len(phone) >= 4 else "***"


def _iso(value: datetime | None) -> str | None:
    return ensure_utc(value).isoformat() if value is not None else None


def _public_outcome(call: Call) -> dict[str, Any] | None:
    """Outcome for API responses; the in-flight finalization marker is hidden."""
    if call.outcome_json is None or call.outcome_json == FINALIZATION_PENDING:
        return None
    return dict(call.outcome_json)


def call_to_dict(call: Call) -> dict[str, Any]:
    return {
        "id": call.id,
        "direction": call.direction,
        "from_number": mask_phone(call.from_number),
        "to_number": mask_phone(call.to_number),
        "status": call.status,
        "started_at": _iso(call.started_at),
        "ended_at": _iso(call.ended_at),
        "summary": call.summary,
        "outcome": _public_outcome(call),
    }


def lead_to_dict(lead: Lead) -> dict[str, Any]:
    return {
        "id": lead.id,
        "full_name": lead.full_name,
        "phone": mask_phone(lead.phone) if lead.phone else None,
        "care_needs": lead.care_needs,
        "state": lead.state,
        "urgency": lead.urgency,
        "qualified": lead.qualified,
        "score": lead.score,
    }


def turn_to_dict(turn: Turn) -> dict[str, Any]:
    return {
        "role": turn.role,
        "text": turn.text,
        "interrupted": turn.interrupted,
        "created_at": _iso(turn.created_at),
    }


def followup_to_dict(followup: FollowUp) -> dict[str, Any]:
    return {
        "id": followup.id,
        "phone": mask_phone(followup.phone),
        "reason": followup.reason,
        "status": followup.status,
        "due_at": _iso(followup.due_at),
        "attempts": followup.attempts,
    }


def alert_to_dict(alert: Alert, *, include_call_id: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": alert.id,
        "kind": alert.kind,
        "message": alert.message,
        "status": alert.status,
        "created_at": _iso(alert.created_at),
    }
    if include_call_id:
        data["call_id"] = alert.call_id
    return data


async def get_repo(request: Request) -> AsyncIterator[Repo]:
    """Per-request repository backed by a short-lived session."""
    async with request.app.state.sessionmaker() as session:
        yield Repo(session)


RepoDep = Annotated[Repo, Depends(get_repo)]


@router.get("/calls")
async def list_calls(
    repo: RepoDep,
    limit: Annotated[
        int, Query(description="Maximum number of calls to return (clamped to 1-200).")
    ] = DEFAULT_CALL_LIMIT,
) -> list[dict[str, Any]]:
    clamped = max(MIN_CALL_LIMIT, min(limit, MAX_CALL_LIMIT))
    calls = await repo.list_calls(clamped)
    return [call_to_dict(call) for call in calls]


@router.get("/calls/{call_id}")
async def get_call(call_id: str, repo: RepoDep) -> dict[str, Any]:
    call = await repo.get_call(call_id)
    if call is None:
        raise HTTPException(status_code=404, detail="call not found")
    turns = await repo.list_turns(call_id)
    lead = await repo.get_lead(call_id)
    answers = await repo.list_form_answers(call_id)
    followups = await repo.list_followups(call_id)
    alerts = await repo.list_alerts(call_id)
    form_answers: dict[str, dict[str, str]] = {}
    for row in answers:
        form_answers.setdefault(row.form_id, {})[row.field_key] = row.answer
    return {
        "call": call_to_dict(call),
        "transcript": [turn_to_dict(turn) for turn in turns],
        "lead": lead_to_dict(lead) if lead is not None else None,
        "form_answers": form_answers,
        "followups": [followup_to_dict(followup) for followup in followups],
        "alerts": [alert_to_dict(alert) for alert in alerts],
    }


@router.get("/leads")
async def list_leads(repo: RepoDep) -> list[dict[str, Any]]:
    return [lead_to_dict(lead) for lead in await repo.list_leads()]


@router.get("/alerts")
async def list_alerts(repo: RepoDep) -> list[dict[str, Any]]:
    alerts = await repo.list_alerts()
    return [alert_to_dict(alert, include_call_id=True) for alert in alerts]

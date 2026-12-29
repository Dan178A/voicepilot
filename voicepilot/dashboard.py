"""Public HTML dashboard listing recent calls with phone numbers masked (spec §5)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from voicepilot.api import mask_phone
from voicepilot.repo import FINALIZATION_PENDING, Repo
from voicepilot.timeutil import ensure_utc

DASHBOARD_LIMIT = 50
NO_OUTCOME_LABEL = "—"

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

router = APIRouter()


def outcome_label(outcome_json: dict[str, Any] | None) -> str:
    """Return the outcome name; missing or still-pending outcomes render as a dash."""
    if not outcome_json or outcome_json == FINALIZATION_PENDING:
        return NO_OUTCOME_LABEL
    outcome = outcome_json.get("outcome")
    return str(outcome) if outcome else NO_OUTCOME_LABEL


@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request) -> HTMLResponse:
    async with request.app.state.sessionmaker() as session:
        calls = await Repo(session).list_calls(DASHBOARD_LIMIT)
    rows = [
        {
            "id": call.id,
            "direction": call.direction,
            "from_masked": mask_phone(call.from_number),
            "status": call.status,
            "started_at": ensure_utc(call.started_at).strftime("%Y-%m-%d %H:%M UTC"),
            "outcome_label": outcome_label(call.outcome_json),
            "summary": call.summary or "",
        }
        for call in calls
    ]
    return templates.TemplateResponse(request, "dashboard.html", {"calls": rows})

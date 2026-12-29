"""Agent tools: OpenAI schemas, lead scoring and JSON-returning executors (spec §7)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from voicepilot.config import Settings
from voicepilot.followups import FollowupService
from voicepilot.forms import FormDefinition
from voicepilot.models import Alert, Lead
from voicepilot.phone import normalize_phone
from voicepilot.repo import Repo
from voicepilot.timeutil import ensure_utc, utcnow

LEAD_REQUIRED_FIELDS: tuple[str, ...] = ("full_name", "phone", "care_needs", "urgency")
LEAD_SCORE_WEIGHTS: dict[str, int] = {
    "full_name": 20,
    "phone": 20,
    "care_needs": 20,
    "state": 15,
    "zip": 15,
}
URGENCY_SCORE = 10
URGENT_URGENCIES = frozenset({"high", "medium"})

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "lookup_caller",
            "description": (
                "Look up a previous lead by phone number to see if this caller has contacted "
                "BrightPath Home Care before."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "phone": {
                        "type": "string",
                        "description": "Phone number to look up, in E.164 format when known.",
                    },
                },
                "required": ["phone"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "qualify_lead",
            "description": (
                "Save or update the caller's lead details, score how qualified the lead is, "
                "and report which required fields are still missing."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "full_name": {"type": "string", "description": "Caller's full name."},
                    "phone": {"type": "string", "description": "Best callback phone number."},
                    "relationship": {
                        "type": "string",
                        "description": "Who the care is for (self, parent, etc.).",
                    },
                    "care_needs": {
                        "type": "string",
                        "description": "What kind of help is needed at home.",
                    },
                    "state": {"type": "string", "description": "Two-letter US state code."},
                    "zip": {"type": "string", "description": "ZIP code."},
                    "urgency": {
                        "type": "string",
                        "enum": ["high", "medium", "low", "none"],
                        "default": "none",
                        "description": "How soon care is needed.",
                    },
                    "consent": {
                        "type": "boolean",
                        "default": False,
                        "description": "Whether the caller consented to be contacted.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "record_form_answer",
            "description": (
                "Record the caller's answer to one intake form field using the field keys from "
                "the system prompt. Returns progress and the next question to ask."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "field_key": {
                        "type": "string",
                        "description": "Key of the intake form field being answered.",
                    },
                    "answer": {
                        "type": "string",
                        "description": "The caller's answer to the field question.",
                    },
                },
                "required": ["field_key", "answer"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_followup",
            "description": (
                "Schedule an outbound follow-up call. Respects opt-outs and the TCPA calling "
                "window (8:00-21:00 local time of the person being called)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "phone": {"type": "string", "description": "Phone number to call back."},
                    "reason": {"type": "string", "description": "Why the follow-up is needed."},
                    "due_in_hours": {
                        "type": "number",
                        "default": 24,
                        "description": "Hours from now when the follow-up should happen.",
                    },
                },
                "required": ["phone", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "alert_team",
            "description": (
                "Create an alert for the BrightPath Home Care team when someone urgently needs "
                "help or there are signs of risk."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "Short description of what the team needs to know.",
                    },
                    "urgency": {
                        "type": "string",
                        "enum": ["high", "medium", "low"],
                        "default": "medium",
                        "description": "How urgent the alert is.",
                    },
                },
                "required": ["message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "transfer_to_human",
            "description": (
                "Request a transfer of the call to a human team member. Use when the caller "
                "asks for a person or when there is any risk."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Why the caller needs a human team member.",
                    },
                },
                "required": ["reason"],
            },
        },
    },
]


@dataclass
class ToolContext:
    call_id: str
    repo: Repo
    settings: Settings
    caller_phone: str
    followup_service: FollowupService | None = None
    form: FormDefinition | None = None
    alert_sink: Callable[[Alert], Awaitable[bool]] | None = None


class _Args(BaseModel):
    model_config = ConfigDict(extra="ignore")


class LookupArgs(_Args):
    phone: str


class QualifyArgs(_Args):
    full_name: str | None = None
    phone: str | None = None
    relationship: str | None = None
    care_needs: str | None = None
    state: str | None = None
    zip: str | None = None
    urgency: Literal["high", "medium", "low", "none"] = "none"
    consent: bool = False


class FormAnswerArgs(_Args):
    field_key: str
    answer: str


class FollowupArgs(_Args):
    phone: str
    reason: str
    due_in_hours: float = 24.0


class AlertArgs(_Args):
    message: str
    urgency: Literal["high", "medium", "low"] = "medium"


class TransferArgs(_Args):
    reason: str


def lead_score(fields: dict[str, Any]) -> tuple[bool, int]:
    """Return ``(qualified, score)`` for a lead's collected fields (spec §7)."""
    score = sum(weight for key, weight in LEAD_SCORE_WEIGHTS.items() if fields.get(key))
    urgency = fields.get("urgency") or "none"
    if urgency in URGENT_URGENCIES:
        score += URGENCY_SCORE
    has_required = all(fields.get(key) for key in ("full_name", "phone", "care_needs"))
    qualified = bool(has_required) and urgency != "none"
    return qualified, score


def _missing_fields(fields: dict[str, Any]) -> list[str]:
    return [key for key in LEAD_REQUIRED_FIELDS if not fields.get(key)]


def _lead_to_fields(lead: Lead) -> dict[str, Any]:
    """Map stored lead columns back to the tool/scoring field keys (``zip_code`` → ``zip``)."""
    return {
        "full_name": lead.full_name,
        "phone": lead.phone,
        "relationship": lead.relationship,
        "care_needs": lead.care_needs,
        "state": lead.state,
        "zip": lead.zip_code,
        "urgency": lead.urgency,
        "consent": lead.consent,
    }


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", ())) or "arguments"
        parts.append(f"{loc}: {err.get('msg', 'invalid value')}")
    return "; ".join(parts) or str(exc)


async def _dispatch(name: str, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if name == "lookup_caller":
        args = LookupArgs.model_validate(arguments)
        phone = normalize_phone(args.phone)
        if phone is None:
            return {"ok": False, "error": "invalid phone"}
        lead = await ctx.repo.find_lead_by_phone(phone)
        if lead is None:
            return {"found": False}
        return {
            "found": True,
            "full_name": lead.full_name,
            "care_needs": lead.care_needs,
            "state": lead.state,
        }

    if name == "qualify_lead":
        args = QualifyArgs.model_validate(arguments)
        # Only fields the LLM actually supplied: unset defaults must not overwrite
        # urgency/consent captured in earlier calls.
        provided = args.model_dump(exclude_none=True, exclude_unset=True)
        if args.phone is not None:
            normalized_phone = normalize_phone(args.phone)
            if normalized_phone is None:
                return {"ok": False, "error": "invalid phone"}
            provided["phone"] = normalized_phone
        merged: dict[str, Any] = {}
        existing = await ctx.repo.get_lead(ctx.call_id)
        if existing is not None:
            merged.update(_lead_to_fields(existing))
        merged.update(provided)
        qualified, score = lead_score(merged)
        await ctx.repo.upsert_lead(ctx.call_id, {**merged, "qualified": qualified, "score": score})
        return {
            "ok": True,
            "qualified": qualified,
            "score": score,
            "missing_fields": _missing_fields(merged),
        }

    if name == "record_form_answer":
        args = FormAnswerArgs.model_validate(arguments)
        if ctx.form is None:
            return {"ok": False, "error": "no form loaded"}
        if not any(field.key == args.field_key for field in ctx.form.fields):
            return {"ok": False, "error": f"unknown field: {args.field_key}"}
        await ctx.repo.set_form_answer(ctx.call_id, ctx.form.form_id, args.field_key, args.answer)
        answers = await ctx.repo.get_form_answers(ctx.call_id, ctx.form.form_id)
        progress = f"{len(answers)}/{len(ctx.form.fields)}"
        next_field = next((field for field in ctx.form.fields if field.key not in answers), None)
        return {
            "ok": True,
            "saved": True,
            "progress": progress,
            "next_question": next_field.question if next_field is not None else None,
        }

    if name == "schedule_followup":
        args = FollowupArgs.model_validate(arguments)
        phone = normalize_phone(args.phone)
        if phone is None:
            return {"ok": False, "error": "invalid phone"}
        if ctx.followup_service is None:
            return {"ok": False, "error": "followups unavailable"}
        due_at = utcnow() + timedelta(hours=args.due_in_hours)
        followup = await ctx.followup_service.schedule(
            ctx.call_id, phone, args.reason, due_at=due_at
        )
        if followup is None:
            return {"ok": True, "scheduled": False, "reason": "opted_out"}
        return {
            "ok": True,
            "scheduled": True,
            "followup_id": followup.id,
            "due_at": ensure_utc(followup.due_at).isoformat(),
        }

    if name == "alert_team":
        args = AlertArgs.model_validate(arguments)
        alert = await ctx.repo.create_alert(ctx.call_id, "urgent_help", args.message)
        sent = False
        if ctx.alert_sink is not None:
            sent = bool(await ctx.alert_sink(alert))
            if sent:
                await ctx.repo.set_alert_status(alert.id, "sent", utcnow())
        return {"ok": True, "alert_id": alert.id, "sent": sent}

    if name == "transfer_to_human":
        args = TransferArgs.model_validate(arguments)
        await ctx.repo.set_transfer_requested(ctx.call_id, args.reason)
        return {"ok": True, "transfer": "requested"}

    return {"ok": False, "error": f"unknown tool: {name}"}


async def execute_tool(name: str, arguments: dict[str, Any], ctx: ToolContext) -> str:
    """Execute a tool by name and always return a JSON string (never raises)."""
    try:
        result = await _dispatch(name, arguments, ctx)
    except ValidationError as exc:
        result = {"ok": False, "error": f"invalid arguments: {_format_validation_error(exc)}"}
        with suppress(Exception):
            if not ctx.repo.session.is_active:
                await ctx.repo.rollback()
    except Exception as exc:  # tool failures are reported to the LLM as JSON, never raised
        result = {"ok": False, "error": f"tool failed: {exc}"}
        # A failed flush/commit leaves the shared session in "pending rollback"
        # (SQLAlchemy ``is_active`` is False); clear it so later
        # system_prompt()/respond() calls keep working. Guarded so a healthy
        # session is never rolled back (rollback expires loaded objects).
        with suppress(Exception):
            if not ctx.repo.session.is_active:
                await ctx.repo.rollback()
    return json.dumps(result)

"""Post-call outcome extraction, fallback summary and finalization (spec §10)."""

from __future__ import annotations

from contextlib import suppress
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from voicepilot.llm import LLMClient
from voicepilot.models import Call, Turn
from voicepilot.repo import FINALIZATION_PENDING, Repo
from voicepilot.webhooks import WebhookDispatcher

SUMMARY_MAX_CHARS = 280
EMPTY_CALL_SUMMARY = "No conversation content was recorded."
DEFAULT_FALLBACK_SUMMARY = "Call completed."

SUMMARY_SYSTEM = (
    "You summarize a home-care intake phone call. Return ONLY a JSON object with exactly these "
    "keys: intent (one of new_lead, existing_client, follow_up, general_question, complaint, "
    "other), summary (string, 2 sentences max), outcome (one of qualified, callback_requested, "
    "transferred, information_only, not_qualified, voicemail, unknown), urgency (high, medium, "
    "low, none), needs_followup (boolean), key_points (array of strings), red_flags (array of "
    "strings)."
)


class CallOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal[
        "new_lead", "existing_client", "follow_up", "general_question", "complaint", "other"
    ]
    summary: str
    outcome: Literal[
        "qualified",
        "callback_requested",
        "transferred",
        "information_only",
        "not_qualified",
        "voicemail",
        "unknown",
    ]
    urgency: Literal["high", "medium", "low", "none"]
    needs_followup: bool
    key_points: list[str] = Field(default_factory=list)
    red_flags: list[str] = Field(default_factory=list)


def parse_outcome(text: str) -> CallOutcome | None:
    """Extract and validate the first ``{...}`` JSON object in ``text``."""
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        return None
    try:
        return CallOutcome.model_validate_json(text[start : end + 1])
    except ValueError:
        return None


def fallback_outcome(turns: list[Turn], call: Call) -> CallOutcome:
    """Deterministic outcome used when the summary LLM fails or returns garbage."""
    summary = DEFAULT_FALLBACK_SUMMARY
    for turn in reversed(turns):
        if turn.role == "assistant" and turn.text:
            summary = turn.text[:SUMMARY_MAX_CHARS]
            break
    return CallOutcome(
        intent="other",
        summary=summary,
        outcome="transferred" if call.transfer_requested else "unknown",
        urgency="none",
        needs_followup=False,
    )


async def finalize_call(
    call_id: str,
    repo: Repo,
    llm: LLMClient,
    dispatcher: WebhookDispatcher,
) -> CallOutcome | None:
    """Summarize a finished call once and deliver the signed ``call.completed`` webhook.

    Idempotent and safe under concurrency: when ``call.outcome_json`` is already
    stored the outcome is returned without calling the LLM or re-sending the
    webhook; a pending marker means another finalization is in progress
    (returns ``None``); otherwise the caller must win ``repo.claim_finalization``
    (atomic conditional UPDATE) before summarizing and delivering.
    """
    call = await repo.get_call(call_id)
    if call is None:
        return None
    if call.outcome_json is not None:
        if call.outcome_json == FINALIZATION_PENDING:
            return None
        return CallOutcome.model_validate(call.outcome_json)
    if not await repo.claim_finalization(call_id):
        return None

    try:
        turns = await repo.list_turns(call_id)
        if not turns:
            outcome = CallOutcome(
                intent="other",
                summary=EMPTY_CALL_SUMMARY,
                outcome="unknown",
                urgency="none",
                needs_followup=False,
            )
        else:
            transcript = "\n".join(f"{turn.role}: {turn.text}" for turn in turns)
            try:
                reply = await llm.complete(
                    SUMMARY_SYSTEM, [{"role": "user", "content": transcript}], []
                )
            except Exception:
                outcome = fallback_outcome(turns, call)
            else:
                outcome = parse_outcome(reply.text or "") or fallback_outcome(turns, call)

        updated = await repo.set_outcome(call_id, outcome.summary, outcome.model_dump())
        await dispatcher.deliver_call_completed(updated if updated is not None else call)
        return outcome
    except Exception:
        # Do not leave the call stuck on the pending marker: release the claim
        # (only if the outcome was not persisted) so a later finalize can retry.
        with suppress(Exception):
            if not repo.session.is_active:
                await repo.rollback()
        with suppress(Exception):
            await repo.release_finalization(call_id)
        raise

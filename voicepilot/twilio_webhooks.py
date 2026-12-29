"""Twilio webhook endpoints: voice TwiML, connect/transfer and status callbacks."""

import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from voicepilot.postcall import finalize_call
from voicepilot.repo import Repo
from voicepilot.security import validate_twilio_signature
from voicepilot.timeutil import utcnow

log = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks/twilio", tags=["twilio"])

XML_MEDIA_TYPE = "application/xml"
FINAL_STATUSES = frozenset({"completed", "failed"})
TERMINAL_STATUSES = FINAL_STATUSES | {"transferred"}
STATUS_MAP: dict[str, str] = {
    "queued": "queued",
    "ringing": "queued",
    "in-progress": "in_progress",
    "completed": "completed",
    "failed": "failed",
    "busy": "failed",
    "no-answer": "failed",
    "canceled": "failed",
}


def build_relay_twiml(
    call_id: str, ws_base: str, action_url: str, voice: str, language: str
) -> str:
    return (
        f'<Response><Connect action="{action_url}">'
        f'<ConversationRelay url="{ws_base}/ws/relay/{call_id}" '
        f'voice="{voice}" language="{language}" /></Connect></Response>'
    )


def build_transfer_twiml(to_number: str) -> str:
    return f"<Response><Dial>{to_number}</Dial></Response>"


def build_hangup_twiml() -> str:
    return "<Response><Hangup/></Response>"


def _xml(content: str) -> Response:
    return Response(content=content, media_type=XML_MEDIA_TYPE)


async def _form_params(request: Request) -> dict[str, str]:
    form = await request.form()
    return {k: str(v) for k, v in form.items()}


def _verify(request: Request, params: dict[str, str]) -> bool:
    s = request.app.state.settings
    if not s.twilio_validate_signature:
        return True
    url = f"{s.public_base_url}{request.url.path}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    return validate_twilio_signature(
        url, params, request.headers.get("X-Twilio-Signature", ""), s.twilio_auth_token
    )


@router.post("/voice")
async def voice(request: Request, followup_id: int | None = None) -> Response:
    params = await _form_params(request)
    if not _verify(request, params):
        return Response(status_code=403)
    from_number = params.get("From", "").strip()
    to_number = params.get("To", "").strip()
    if not from_number or not to_number:
        raise HTTPException(status_code=400, detail="missing From/To")
    s = request.app.state.settings
    async with request.app.state.sessionmaker() as session:
        repo = Repo(session)
        call = await repo.create_call(
            direction="outbound" if followup_id else "inbound",
            from_number=from_number,
            to_number=to_number,
            twilio_call_sid=params.get("CallSid"),
        )
        call_id = call.id
        if followup_id:
            followup = await repo.get_followup(followup_id)
            if followup is not None and followup.status == "scheduled":
                await repo.update_followup(followup_id, status="placed")
    action_url = f"{s.public_base_url}/webhooks/twilio/connect/{call_id}"
    twiml = build_relay_twiml(call_id, s.ws_base_url, action_url, s.relay_voice, s.relay_language)
    return _xml(twiml)


@router.post("/connect/{call_id}")
async def connect(call_id: str, request: Request) -> Response:
    params = await _form_params(request)
    if not _verify(request, params):
        return Response(status_code=403)
    s = request.app.state.settings
    async with request.app.state.sessionmaker() as session:
        repo = Repo(session)
        call = await repo.get_call(call_id)
        if call is None:
            raise HTTPException(status_code=404, detail="call not found")
        if call.transfer_requested:
            await repo.update_call_status(
                call_id, "transferred", ended_at=call.ended_at or utcnow()
            )
            return _xml(build_transfer_twiml(s.human_transfer_number))
        await repo.update_call_status(call_id, "completed", ended_at=call.ended_at or utcnow())
    return _xml(build_hangup_twiml())


@router.post("/status")
async def status(request: Request) -> Response:
    params = await _form_params(request)
    if not _verify(request, params):
        return Response(status_code=403)
    mapped = STATUS_MAP.get(params.get("CallStatus", ""))
    sid = params.get("CallSid")
    if mapped is None or not sid:
        return Response(status_code=204)
    is_final = mapped in FINAL_STATUSES
    async with request.app.state.sessionmaker() as session:
        repo = Repo(session)
        call = await repo.get_call_by_sid(sid)
        if call is None:
            return Response(status_code=204)
        if call.status in TERMINAL_STATUSES:
            # Monotonic: terminal statuses (completed, failed, transferred) are
            # never overwritten. A transferred call still records its end time
            # on a final callback and finalizes below when outcome is missing.
            if call.status == "transferred" and is_final and call.ended_at is None:
                await repo.update_call_status(call.id, "transferred", ended_at=utcnow())
        elif not (call.status == "in_progress" and mapped == "queued") and call.status != mapped:
            # Monotonic: never downgrade in_progress back to queued.
            ended_at = utcnow() if is_final and call.ended_at is None else call.ended_at
            await repo.update_call_status(call.id, mapped, ended_at=ended_at)
        if is_final and call.outcome_json is None:
            try:
                await finalize_call(
                    call.id, repo, request.app.state.llm, request.app.state.dispatcher
                )
            except Exception:
                log.warning("finalize_call failed for call %s", call.id, exc_info=True)
    return Response(status_code=204)

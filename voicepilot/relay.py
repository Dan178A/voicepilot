"""ConversationRelay WebSocket endpoint (spec §6)."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from voicepilot.agent import GREETING, AgentSession
from voicepilot.forms import SAMPLE_FORM_PATH, load_form
from voicepilot.postcall import finalize_call
from voicepilot.repo import Repo
from voicepilot.timeutil import utcnow
from voicepilot.tools import ToolContext

log = logging.getLogger(__name__)

router = APIRouter()

AGENT_ERROR_TEXT = "Sorry, I had trouble with that. Could you say it again?"


@router.websocket("/ws/relay/{call_id}")
async def relay_ws(websocket: WebSocket, call_id: str) -> None:
    await websocket.accept()
    app = websocket.app
    settings = app.state.settings
    sessionmaker = app.state.sessionmaker

    async with sessionmaker() as session:
        call = await Repo(session).get_call(call_id)
    if call is None:
        await websocket.close(code=1008)
        return

    try:
        form = load_form(SAMPLE_FORM_PATH)
    except Exception:
        form = None

    try:
        # The agent gets its own session for the whole WS lifetime, touched only by
        # the response task; the receive loop uses short-lived sessions so the two
        # never share an AsyncSession (concurrent use is unsupported by SQLAlchemy).
        async with sessionmaker() as agent_session:
            agent_repo = Repo(agent_session)
            ctx = ToolContext(
                call_id=call.id,
                repo=agent_repo,
                settings=settings,
                caller_phone=call.from_number,
                followup_service=app.state.followup_service,
                form=form,
                alert_sink=app.state.dispatcher.deliver_alert,
            )
            session_agent = AgentSession(call, agent_repo, app.state.llm, settings, ctx, form=form)

            current_task: asyncio.Task[None] | None = None
            generation = 0

            async def send_text(text: str) -> None:
                await websocket.send_json({"type": "text", "token": text, "last": True})

            async def cancel_current() -> None:
                nonlocal current_task
                task = current_task
                current_task = None
                if task is None:
                    return
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task

            async def record_turn(role: str, text: str) -> None:
                async with sessionmaker() as short_session:
                    await Repo(short_session).add_turn(call.id, role, text)

            async def run_reply(prompt_generation: int, text: str) -> None:
                try:
                    reply = await session_agent.respond(text)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("agent error: %s", type(exc).__name__)
                    reply = AGENT_ERROR_TEXT
                if prompt_generation != generation:
                    return
                await record_turn("assistant", reply)
                if prompt_generation != generation:
                    return
                await send_text(reply)
                # A transfer requested by a tool is only acted upon after the
                # caller has heard the reply: reload the call from the database
                # and end the ConversationRelay session so Twilio invokes the
                # <Connect action> (/webhooks/twilio/connect/{call_id}) -> <Dial>.
                async with sessionmaker() as fresh_session:
                    fresh_call = await Repo(fresh_session).get_call(call.id)
                if fresh_call is None or not fresh_call.transfer_requested:
                    return
                if prompt_generation != generation:
                    return
                await websocket.send_json(
                    {
                        "type": "end",
                        "handoffData": json.dumps({"reason": fresh_call.handoff_reason or ""}),
                    }
                )
                await websocket.close(code=1000)

            try:
                while True:
                    try:
                        msg = await websocket.receive_json()
                    except WebSocketDisconnect:
                        break
                    except ValueError:
                        # Malformed/non-JSON frames (e.g. stray text) are ignored.
                        continue
                    if not isinstance(msg, dict):
                        continue
                    mtype = msg.get("type")
                    if mtype == "setup":
                        await send_text(GREETING)
                    elif mtype == "prompt":
                        # Partial transcripts (``last`` false) are not actionable.
                        if not msg.get("last", True):
                            continue
                        text = str(msg.get("voicePrompt", "")).strip()
                        if not text:
                            continue
                        # Bump the generation before cancelling so a task that is
                        # finishing concurrently can no longer send a stale reply.
                        generation += 1
                        prompt_generation = generation
                        await cancel_current()
                        session_agent.drop_dangling_tool_calls()
                        await record_turn("caller", text)
                        current_task = asyncio.create_task(run_reply(prompt_generation, text))
                    elif mtype == "interrupt":
                        generation += 1
                        await cancel_current()
                        session_agent.drop_dangling_tool_calls()
                        await record_turn("system", "caller interrupted")
                    elif mtype == "dtmf":
                        await record_turn("system", f"dtmf: {msg.get('digit', '')}")
                    elif mtype == "end":
                        break
            finally:
                generation += 1
                await cancel_current()
                session_agent.drop_dangling_tool_calls()
    finally:
        with suppress(Exception):
            # Fresh session so we observe changes committed by other sessions
            # (e.g. the Twilio /status callback) instead of a stale identity map.
            async with sessionmaker() as end_session:
                end_repo = Repo(end_session)
                fresh = await end_repo.get_call(call.id)
                if fresh is not None and fresh.status != "transferred":
                    await end_repo.update_call_status(
                        call.id, "completed", ended_at=fresh.ended_at or utcnow()
                    )
        # Close the websocket BEFORE finalize_call: Twilio requests
        # /webhooks/twilio/connect/{call_id} (<Dial>) as soon as the relay closes,
        # so slow LLM/webhook work must not delay the socket close.
        with suppress(Exception):
            await websocket.close()
        with suppress(Exception):
            async with sessionmaker() as end_session:
                await finalize_call(call.id, Repo(end_session), app.state.llm, app.state.dispatcher)

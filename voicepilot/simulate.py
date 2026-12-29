"""Offline CLI simulator: scripted calls through the real agent, tools, post-call and webhooks.

Run ``python -m voicepilot.simulate --scenario qualify`` to replay a full call without any
network access: FakeLLM for the conversation and the post-call summary, FakeTwilioClient for
outbound calls, and an ``httpx.MockTransport`` that captures the signed webhooks.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any, TypedDict

import httpx

from voicepilot.agent import AgentSession
from voicepilot.api import lead_to_dict, mask_phone
from voicepilot.config import Settings
from voicepilot.db import init_db, make_engine, make_sessionmaker
from voicepilot.followups import FollowupService
from voicepilot.forms import SAMPLE_FORM_PATH, load_form
from voicepilot.llm import FakeLLM, LLMReply, ToolCall
from voicepilot.postcall import finalize_call
from voicepilot.repo import Repo
from voicepilot.timeutil import ensure_utc, utcnow
from voicepilot.tools import ToolContext
from voicepilot.twilio_client import FakeTwilioClient
from voicepilot.webhooks import WebhookDispatcher

CALLER_PHONE = "+15551230001"
BUSINESS_NUMBER = "+15550100000"
CLIENT_WEBHOOK_URL = "https://crm.example/hook"
ALERTS_WEBHOOK_URL = "https://alerts.example/hook"
PUBLIC_BASE_URL = "https://voicepilot.example"
DEFAULT_DB_FILENAME = "simulate.db"


class Scenario(TypedDict):
    utterances: list[str]
    replies: list[LLMReply]
    expected_outcome: str
    summary_outcome: dict[str, Any]


def _tool(call_id: str, name: str, arguments: dict[str, Any]) -> LLMReply:
    return LLMReply(None, [ToolCall(call_id, name, arguments)])


SCENARIOS: dict[str, Scenario] = {
    "qualify": {
        "utterances": [
            "Hi, I need help caring for my mother at home.",
            "My name is Ana Rivera. You can reach me at the number I'm calling from.",
            "She lives in Miami, Florida 33101 and needs help with bathing and meals. It's urgent.",
        ],
        "replies": [
            _tool("q1", "lookup_caller", {"phone": CALLER_PHONE}),
            LLMReply(
                "I'd be glad to help. May I have your full name and confirm the best number "
                "to reach you?",
                [],
            ),
            _tool(
                "q2",
                "qualify_lead",
                {
                    "full_name": "Ana Rivera",
                    "phone": CALLER_PHONE,
                    "relationship": "daughter",
                    "consent": True,
                },
            ),
            LLMReply(
                "Thank you, Ana. What kind of help does she need, where does she live, and "
                "how soon is it needed?",
                [],
            ),
            _tool(
                "q3",
                "qualify_lead",
                {
                    "care_needs": "bathing and meals",
                    "state": "FL",
                    "zip": "33101",
                    "urgency": "high",
                },
            ),
            LLMReply(
                "Thanks, Ana. I've recorded that your mother needs urgent help with bathing "
                "and meals in Miami. Our team will call you shortly to go over next steps.",
                [],
            ),
        ],
        "expected_outcome": "qualified",
        "summary_outcome": {
            "intent": "new_lead",
            "summary": (
                "Ana Rivera called about urgent care for her mother in Miami, FL. She needs "
                "help with bathing and meals and the lead is qualified for a callback."
            ),
            "outcome": "qualified",
            "urgency": "high",
            "needs_followup": True,
            "key_points": [
                "Mother needs help with bathing and meals",
                "Urgent request in Miami, FL 33101",
            ],
            "red_flags": [],
        },
    },
    "form": {
        "utterances": [
            "I'd like to fill out the intake form for home care.",
            "My name is Luis Ortega. I was born on March 4th, 1958, and I'm calling for myself.",
            "I live alone and I need help with dressing and getting to appointments. "
            "I need care within the next week.",
            "I have Medicare through Humana. Please have someone call me back tomorrow to confirm.",
        ],
        "replies": [
            LLMReply(
                "Of course. Let's go through it together. May I start with your full name?", []
            ),
            LLMReply(
                None,
                [
                    ToolCall(
                        "f1",
                        "record_form_answer",
                        {"field_key": "full_name", "answer": "Luis Ortega"},
                    ),
                    ToolCall(
                        "f2",
                        "record_form_answer",
                        {"field_key": "date_of_birth", "answer": "1958-03-04"},
                    ),
                    ToolCall(
                        "f3", "record_form_answer", {"field_key": "relationship", "answer": "self"}
                    ),
                ],
            ),
            LLMReply(
                "Thank you, Luis. Do you live alone, what kind of help do you need, and how "
                "soon do you need it?",
                [],
            ),
            LLMReply(
                None,
                [
                    ToolCall(
                        "f4",
                        "record_form_answer",
                        {
                            "field_key": "care_needs",
                            "answer": "dressing and getting to appointments",
                        },
                    ),
                    ToolCall(
                        "f5",
                        "record_form_answer",
                        {"field_key": "living_situation", "answer": "lives alone"},
                    ),
                    ToolCall(
                        "f6",
                        "record_form_answer",
                        {"field_key": "urgency", "answer": "within the next week"},
                    ),
                ],
            ),
            LLMReply("Got it. Do you have health insurance? If so, which provider?", []),
            _tool(
                "f7",
                "record_form_answer",
                {"field_key": "insurance_provider", "answer": "Medicare through Humana"},
            ),
            _tool(
                "f8",
                "schedule_followup",
                {
                    "phone": CALLER_PHONE,
                    "reason": (
                        "Caller asked for a callback tomorrow to confirm next steps "
                        "after the intake form"
                    ),
                    "due_in_hours": 24,
                },
            ),
            LLMReply(
                "Perfect. I've saved all of your answers and scheduled a callback for tomorrow. "
                "Someone from our team will confirm next steps with you.",
                [],
            ),
        ],
        "expected_outcome": "callback_requested",
        "summary_outcome": {
            "intent": "new_lead",
            "summary": (
                "Luis Ortega completed the home care intake form and asked for a callback "
                "tomorrow to confirm next steps."
            ),
            "outcome": "callback_requested",
            "urgency": "medium",
            "needs_followup": True,
            "key_points": [
                "Intake form completed (7/7 fields)",
                "Prefers care within the next week",
                "Callback requested for tomorrow",
            ],
            "red_flags": [],
        },
    },
    "followup": {
        "utterances": [
            "Hi, I'm driving right now. Can someone call me back later today?",
            "Sure, my name is Maria Gomez and this number is fine. I was asking about care for "
            "my father who needs help after surgery.",
            "Evening is better, maybe around 6 or 7. Thanks.",
        ],
        "replies": [
            _tool(
                "u1",
                "schedule_followup",
                {
                    "phone": CALLER_PHONE,
                    "reason": (
                        "Caller asked for a callback later today about home care for her "
                        "father after surgery"
                    ),
                    "due_in_hours": 4,
                },
            ),
            LLMReply("Of course. May I have your name so the team knows who to ask for?", []),
            _tool(
                "u2",
                "qualify_lead",
                {
                    "full_name": "Maria Gomez",
                    "phone": CALLER_PHONE,
                    "relationship": "daughter",
                    "care_needs": "help for her father after surgery",
                    "consent": True,
                },
            ),
            LLMReply("Thank you, Maria. Is there a time that works best for the callback?", []),
            LLMReply(
                "Perfect. I've scheduled a callback for you. Our team calls between 8 a.m. and "
                "9 p.m. your local time. Talk to you then.",
                [],
            ),
        ],
        "expected_outcome": "callback_requested",
        "summary_outcome": {
            "intent": "follow_up",
            "summary": (
                "Maria Gomez asked for a callback later today about care for her father after "
                "surgery. A follow-up call is scheduled inside the TCPA calling window."
            ),
            "outcome": "callback_requested",
            "urgency": "medium",
            "needs_followup": True,
            "key_points": [
                "Callback requested for this evening",
                "Father needs help after surgery",
            ],
            "red_flags": [],
        },
    },
    "transfer": {
        "utterances": [
            "My mother fell this morning and I'm really worried. I need to talk to a person "
            "right now.",
            "Yes, please connect me to someone from your team.",
        ],
        "replies": [
            _tool(
                "t1",
                "alert_team",
                {
                    "message": "Caller's mother fell this morning and needs urgent help",
                    "urgency": "high",
                },
            ),
            _tool(
                "t2",
                "transfer_to_human",
                {"reason": "Caller requested a human team member for an urgent situation"},
            ),
            LLMReply(
                "I'm so sorry to hear that. I'm connecting you with a member of our team right "
                "now. Please stay on the line.",
                [],
            ),
            LLMReply(
                "Absolutely, please hold on while I transfer your call to a care coordinator.",
                [],
            ),
        ],
        "expected_outcome": "transferred",
        "summary_outcome": {
            "intent": "new_lead",
            "summary": (
                "The caller reported that her mother fell this morning and asked to speak "
                "with a person immediately. The call was transferred and an urgent alert was sent."
            ),
            "outcome": "transferred",
            "urgency": "high",
            "needs_followup": False,
            "key_points": [
                "Mother fell this morning",
                "Caller requested a human urgently",
            ],
            "red_flags": ["Possible fall injury - urgent"],
        },
    },
    "callback": {
        "utterances": [
            "Hello, I wanted to ask about your home care services and what they cost.",
            "I see. Could someone call me back tomorrow morning to explain the options?",
            "My name is James Carter. Tomorrow around 10 in the morning works.",
        ],
        "replies": [
            LLMReply(
                "Happy to help. Our care coordinators can explain our services and pricing in "
                "detail, and I can arrange a callback for you. Would you like me to schedule one?",
                [],
            ),
            _tool(
                "b1",
                "schedule_followup",
                {
                    "phone": CALLER_PHONE,
                    "reason": "Caller wants a callback to discuss home care services and pricing",
                    "due_in_hours": 16,
                },
            ),
            LLMReply("Absolutely. May I have your name for the callback?", []),
            _tool(
                "b2",
                "qualify_lead",
                {
                    "full_name": "James Carter",
                    "phone": CALLER_PHONE,
                    "care_needs": "information about home care services and pricing",
                    "urgency": "low",
                    "consent": True,
                },
            ),
            LLMReply(
                "Thank you, James. I've scheduled a callback for you tomorrow morning. A care "
                "coordinator will go over our services and pricing with you then.",
                [],
            ),
        ],
        "expected_outcome": "callback_requested",
        "summary_outcome": {
            "intent": "general_question",
            "summary": (
                "James Carter asked about home care services and pricing and requested a "
                "callback tomorrow morning. A follow-up call is scheduled."
            ),
            "outcome": "callback_requested",
            "urgency": "low",
            "needs_followup": True,
            "key_points": [
                "Asked about services and pricing",
                "Callback requested for tomorrow morning",
            ],
            "red_flags": [],
        },
    },
    "voicemail": {
        "utterances": [
            "You've reached the voicemail of Patricia Nguyen. Please leave a message after the "
            "tone."
        ],
        "replies": [
            LLMReply(
                "Hello, this is Maya from BrightPath Home Care calling about your home care "
                "inquiry. Please call us back at your convenience. Thank you.",
                [],
            )
        ],
        "expected_outcome": "voicemail",
        "summary_outcome": {
            "intent": "other",
            "summary": "The call reached a voicemail greeting and no conversation took place.",
            "outcome": "voicemail",
            "urgency": "none",
            "needs_followup": False,
            "key_points": ["Reached voicemail greeting"],
            "red_flags": [],
        },
    },
}


async def _noop_sleep(seconds: float) -> None:
    return None


async def run_scenario(scenario: str, db_url: str | None = None) -> dict[str, Any]:
    """Replay one scripted call offline and return its call id, outcome, transcript and lead.

    Prints the conversation, lead, outcome and captured webhook deliveries as it goes.
    When ``db_url`` is omitted a temporary SQLite file is used and removed afterwards.
    """
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario: {scenario} (choose from {', '.join(SCENARIOS)})")
    script = SCENARIOS[scenario]

    temp_dir: str | None = None
    if db_url is None:
        temp_dir = tempfile.mkdtemp(prefix="voicepilot-sim-")
        db_url = f"sqlite+aiosqlite:///{Path(temp_dir) / DEFAULT_DB_FILENAME}"

    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        database_url=db_url,
        llm_use_fake=True,
        client_webhook_url=CLIENT_WEBHOOK_URL,
        alerts_webhook_url=ALERTS_WEBHOOK_URL,
        public_base_url=PUBLIC_BASE_URL,
    )

    captured: list[tuple[str, int, bool]] = []

    def handle_webhook(request: httpx.Request) -> httpx.Response:
        event = request.headers.get("X-VoicePilot-Event", "")
        signed = "X-VoicePilot-Signature" in request.headers
        captured.append((event, 200, signed))
        return httpx.Response(200, json={"ok": True})

    engine = make_engine(db_url)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handle_webhook))
    try:
        await init_db(engine)
        async with make_sessionmaker(engine)() as session:
            repo = Repo(session)
            call = await repo.create_call("inbound", CALLER_PHONE, BUSINESS_NUMBER)
            llm = FakeLLM(list(script["replies"]))
            dispatcher = WebhookDispatcher(repo, settings, http, sleep=_noop_sleep)
            followup_service = FollowupService(repo, settings, FakeTwilioClient())
            form = load_form(SAMPLE_FORM_PATH)
            ctx = ToolContext(
                call_id=call.id,
                repo=repo,
                settings=settings,
                caller_phone=call.from_number,
                followup_service=followup_service,
                form=form,
                alert_sink=dispatcher.deliver_alert,
            )
            agent = AgentSession(call, repo, llm, settings, ctx, form=form)

            print(f"Scenario: {scenario}")
            print(f"Call {call.id}: inbound from {mask_phone(call.from_number)}")
            for utterance in script["utterances"]:
                print(f"Caller: {utterance}")
                await repo.add_turn(call.id, "caller", utterance)
                reply = await agent.respond(utterance)
                await repo.add_turn(call.id, "assistant", reply)
                print(f"Maya: {reply}")

            lead = await repo.get_lead(call.id)
            lead_dict = lead_to_dict(lead) if lead is not None else None
            print(f"Lead: {json.dumps(lead_dict)}")

            # Mark the call finished (as the relay/status paths do) before finalizing.
            await repo.update_call_status(call.id, "completed", ended_at=utcnow())

            # The conversation LLM is spent; the summary step gets its own scripted reply.
            summary_llm = FakeLLM([LLMReply(json.dumps(script["summary_outcome"]), [])])
            outcome = await finalize_call(call.id, repo, summary_llm, dispatcher)
            if outcome is None:
                raise RuntimeError(f"finalization did not run for call {call.id}")
            outcome_dict = outcome.model_dump()

            transcript = [
                {
                    "role": turn.role,
                    "text": turn.text,
                    "interrupted": turn.interrupted,
                    "created_at": ensure_utc(turn.created_at).isoformat(),
                }
                for turn in await repo.list_turns(call.id)
            ]

            print(f"Outcome: {json.dumps(outcome_dict)}")
            for event, status_code, signed in captured:
                label = "signed" if signed else "unsigned"
                print(f"Webhook: {event} -> {status_code} ({label})")

            return {
                "call_id": call.id,
                "outcome": outcome_dict,
                "transcript": transcript,
                "lead": lead_dict,
            }
    finally:
        await http.aclose()
        await engine.dispose()
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: ``python -m voicepilot.simulate --scenario qualify``."""
    parser = argparse.ArgumentParser(
        prog="python -m voicepilot.simulate",
        description=(
            "Replay a scripted VoicePilot call completely offline (FakeLLM, FakeTwilioClient "
            "and mock webhooks)."
        ),
    )
    parser.add_argument(
        "--scenario",
        choices=list(SCENARIOS),
        default="qualify",
        help="Scripted conversation to replay (default: qualify).",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="SQLAlchemy database URL (default: a temporary SQLite file that is removed).",
    )
    args = parser.parse_args(argv)
    asyncio.run(run_scenario(args.scenario, db_url=args.db))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Agent session: persona system prompt and the LLM tool-calling loop (spec §6-§7)."""

from __future__ import annotations

import json
from contextlib import suppress
from typing import Any

from voicepilot.config import Settings
from voicepilot.forms import FormDefinition
from voicepilot.llm import LLMClient
from voicepilot.models import Call
from voicepilot.repo import Repo
from voicepilot.tools import TOOL_SCHEMAS, ToolContext, execute_tool

MAX_TOOL_ROUNDS = 4

GREETING = (
    "Thanks for calling BrightPath Home Care. This call is handled by an AI assistant and may "
    "be recorded for quality. How can I help you today?"
)
FALLBACK_TOOL_LIMIT = (
    "Let me make sure someone from our team follows up with you. "
    "Is there a good number to reach you on?"
)
FALLBACK_EMPTY = "Could you tell me a little more about what you need help with?"


class AgentSession:
    """Per-call conversation state: message history, system prompt and tool loop."""

    def __init__(
        self,
        call: Call,
        repo: Repo,
        llm: LLMClient,
        settings: Settings,
        ctx: ToolContext,
        form: FormDefinition | None = None,
    ) -> None:
        self.call = call
        self.repo = repo
        self.llm = llm
        self.settings = settings
        self.ctx = ctx
        self.form = form
        self.messages: list[dict[str, Any]] = []

    async def system_prompt(self) -> str:
        lines = [
            "You are Maya, a warm and patient intake assistant for BrightPath Home Care.",
            "Speak in short sentences and ask one question at a time.",
            "Confirm details back to the caller before saving them with the tools.",
            "Never give medical advice or a diagnosis, and never invent prices or coverage.",
            "If the caller asks for a person or there is any sign of risk, use transfer_to_human.",
            "If someone urgently needs help, use alert_team.",
            "Use lookup_caller, qualify_lead, record_form_answer and schedule_followup as needed.",
            f"Caller phone: {self.ctx.caller_phone}",
        ]
        if self.form is not None:
            lines.append("")
            lines.append(f"Intake form: {self.form.title} (form_id: {self.form.form_id})")
            lines.append("Form fields (field_key: question):")
            lines.extend(f"- {field.key}: {field.question}" for field in self.form.fields)
        lines.append("")
        lines.append("Collected so far:")
        lead = await self.repo.get_lead(self.call.id)
        if lead is None:
            lines.append("Lead: none yet.")
        else:
            lines.append(
                "Lead: "
                f"full_name={lead.full_name}; phone={lead.phone}; "
                f"relationship={lead.relationship}; care_needs={lead.care_needs}; "
                f"state={lead.state}; zip={lead.zip_code}; urgency={lead.urgency}; "
                f"consent={lead.consent}; qualified={lead.qualified}; score={lead.score}"
            )
        if self.form is not None:
            answers = await self.repo.get_form_answers(self.call.id, self.form.form_id)
            if answers:
                lines.append("Form answers:")
                lines.extend(f"- {key}: {answer}" for key, answer in answers.items())
            else:
                lines.append("Form answers: none yet.")
        return "\n".join(lines)

    def drop_dangling_tool_calls(self) -> None:
        """Remove a trailing assistant ``tool_calls`` message that lacks tool results.

        Cancelling ``respond()`` mid tool loop can leave the history ending with an
        assistant message whose ``tool_calls`` are missing matching ``tool``
        messages (or with orphan ``tool`` messages). Sending that history to the
        chat-completions API is rejected, so the incomplete tail is discarded.
        """
        end = len(self.messages) - 1
        while end >= 0 and self.messages[end].get("role") == "tool":
            end -= 1
        trailing_start = end + 1
        if end < 0:
            self.messages.clear()
            return
        message = self.messages[end]
        if message.get("role") != "assistant" or not message.get("tool_calls"):
            # Orphan tool results with no preceding assistant tool_calls message.
            del self.messages[trailing_start:]
            return
        required = {call.get("id") for call in message["tool_calls"]}
        trailing = self.messages[trailing_start:]
        present = {item.get("tool_call_id") for item in trailing}
        if required == present and len(trailing) == len(required):
            return
        del self.messages[end:]

    async def respond(self, user_text: str) -> str:
        # Defensive: if an earlier tool failure left the shared session needing
        # rollback (SQLAlchemy reports it as inactive), clear it before touching
        # the database. A healthy session is left alone (a rollback there would
        # expire already-loaded objects for no reason).
        with suppress(Exception):
            if not self.repo.session.is_active:
                await self.repo.rollback()
        self.messages.append({"role": "user", "content": user_text})
        for _ in range(MAX_TOOL_ROUNDS):
            reply = await self.llm.complete(
                system=await self.system_prompt(),
                messages=self.messages,
                tools=TOOL_SCHEMAS,
            )
            if reply.tool_calls:
                self.messages.append(
                    {
                        "role": "assistant",
                        "content": reply.text or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.name,
                                    "arguments": json.dumps(tc.arguments),
                                },
                            }
                            for tc in reply.tool_calls
                        ],
                    }
                )
                for tc in reply.tool_calls:
                    result = await execute_tool(tc.name, tc.arguments, self.ctx)
                    self.messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
                continue
            text = (reply.text or "").strip()
            if not text:
                self.messages.append({"role": "assistant", "content": FALLBACK_EMPTY})
                return FALLBACK_EMPTY
            self.messages.append({"role": "assistant", "content": text})
            return text
        self.messages.append({"role": "assistant", "content": FALLBACK_TOOL_LIMIT})
        return FALLBACK_TOOL_LIMIT

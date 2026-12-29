"""Tests for AgentSession: system prompt and tool-calling loop (spec §6-§7)."""

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from voicepilot.agent import (
    FALLBACK_EMPTY,
    FALLBACK_TOOL_LIMIT,
    GREETING,
    MAX_TOOL_ROUNDS,
    AgentSession,
)
from voicepilot.config import Settings
from voicepilot.db import init_db, make_engine, make_sessionmaker
from voicepilot.forms import SAMPLE_FORM_PATH, FormDefinition, load_form
from voicepilot.llm import FakeLLM, LLMClient, LLMError, LLMReply, ToolCall
from voicepilot.models import Lead, OptOut
from voicepilot.repo import Repo
from voicepilot.tools import TOOL_SCHEMAS, ToolContext

CALLER_PHONE = "+15551230001"
TOOL_NAMES = [
    "lookup_caller",
    "qualify_lead",
    "record_form_answer",
    "schedule_followup",
    "alert_team",
    "transfer_to_human",
]


@pytest_asyncio.fixture
async def db_engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'agent.db'}")
    await init_db(engine)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def sessionmaker(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return make_sessionmaker(db_engine)


@pytest_asyncio.fixture
async def repo(sessionmaker: async_sessionmaker[AsyncSession]) -> AsyncIterator[Repo]:
    async with sessionmaker() as session:
        yield Repo(session)


class _RaisingLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMReply:
        self.calls += 1
        raise LLMError("upstream down")


async def make_session(
    repo: Repo,
    settings: Settings,
    llm: LLMClient,
    form: FormDefinition | None = None,
) -> AgentSession:
    call = await repo.create_call("inbound", CALLER_PHONE, "+15550100000")
    ctx = ToolContext(
        call_id=call.id,
        repo=repo,
        settings=settings,
        caller_phone=call.from_number,
        form=form,
    )
    return AgentSession(call, repo, llm, settings, ctx, form=form)


def test_agent_constants_are_exact():
    assert MAX_TOOL_ROUNDS == 4
    assert GREETING == (
        "Thanks for calling BrightPath Home Care. This call is handled by an AI assistant and may "
        "be recorded for quality. How can I help you today?"
    )
    assert FALLBACK_TOOL_LIMIT == (
        "Let me make sure someone from our team follows up with you. "
        "Is there a good number to reach you on?"
    )
    assert FALLBACK_EMPTY == "Could you tell me a little more about what you need help with?"


async def test_respond_qualifies_lead_through_tool_loop(repo, settings_factory):
    settings = settings_factory()
    form = load_form(SAMPLE_FORM_PATH)
    arguments = {
        "full_name": "Ana",
        "phone": CALLER_PHONE,
        "relationship": "self",
        "care_needs": "daily help",
        "state": "FL",
        "zip": "33101",
        "urgency": "high",
        "consent": True,
    }
    llm = FakeLLM(
        [
            LLMReply(None, [ToolCall("c1", "qualify_lead", arguments)]),
            LLMReply("Thanks Ana, someone will call you shortly.", []),
        ]
    )
    session = await make_session(repo, settings, llm, form)

    reply = await session.respond("Hi, I need help with care for my mom")

    assert reply == "Thanks Ana, someone will call you shortly."
    lead = await repo.get_lead(session.call.id)
    assert lead is not None
    assert lead.qualified is True
    assert lead.score == 100
    assert lead.full_name == "Ana"
    assert lead.zip_code == "33101"
    assert lead.consent is True

    assert len(llm.calls) == 2
    first = llm.calls[0]
    assert [tool["function"]["name"] for tool in first["tools"]] == TOOL_NAMES
    assert first["tools"] == TOOL_SCHEMAS
    assert "BrightPath Home Care" in first["system"]
    assert f"Caller phone: {CALLER_PHONE}" in first["system"]
    assert "Maya" in first["system"]

    second_messages = llm.calls[1]["messages"]
    assert second_messages[0] == {
        "role": "user",
        "content": "Hi, I need help with care for my mom",
    }
    assistant_tool = second_messages[1]
    assert assistant_tool["role"] == "assistant"
    call_spec = assistant_tool["tool_calls"][0]
    assert call_spec["id"] == "c1"
    assert call_spec["type"] == "function"
    assert call_spec["function"]["name"] == "qualify_lead"
    assert json.loads(call_spec["function"]["arguments"]) == arguments

    tool_messages = [
        m for m in second_messages if m.get("role") == "tool" and m.get("tool_call_id") == "c1"
    ]
    assert len(tool_messages) == 1
    assert json.loads(tool_messages[0]["content"]) == {
        "ok": True,
        "qualified": True,
        "score": 100,
        "missing_fields": [],
    }

    # The system prompt reflects what has been collected on the second round.
    assert "Collected so far:" in llm.calls[1]["system"]
    assert "Ana" in llm.calls[1]["system"]

    assert [m["role"] for m in session.messages] == ["user", "assistant", "tool", "assistant"]
    assert session.messages[-1] == {
        "role": "assistant",
        "content": "Thanks Ana, someone will call you shortly.",
    }


async def test_form_flow_advances_and_unknown_field_recovers(repo, settings_factory):
    settings = settings_factory()
    form = load_form(SAMPLE_FORM_PATH)
    llm = FakeLLM(
        [
            LLMReply(
                None,
                [ToolCall("c1", "record_form_answer", {"field_key": "full_name", "answer": "Ana"})],
            ),
            LLMReply(
                None,
                [ToolCall("c2", "record_form_answer", {"field_key": "bogus", "answer": "x"})],
            ),
            LLMReply("Thanks Ana. What is your date of birth?", []),
        ]
    )
    session = await make_session(repo, settings, llm, form)

    reply = await session.respond("My name is Ana")

    assert reply == "Thanks Ana. What is your date of birth?"
    assert len(llm.calls) == 3

    # The system prompt lists the form fields in order.
    first_system = llm.calls[0]["system"]
    for field in form.fields:
        assert f"- {field.key}: {field.question}" in first_system

    # Turn 2: the first answer is saved with progress and the next question.
    tool_c1 = [m for m in llm.calls[1]["messages"] if m.get("role") == "tool"]
    assert json.loads(tool_c1[-1]["content"]) == {
        "ok": True,
        "saved": True,
        "progress": "1/7",
        "next_question": "What is your date of birth?",
    }

    # Turn 3: the bogus field error is returned to the LLM and the loop keeps going.
    tool_c2 = [
        m
        for m in llm.calls[2]["messages"]
        if m.get("role") == "tool" and m.get("tool_call_id") == "c2"
    ]
    assert len(tool_c2) == 1
    assert json.loads(tool_c2[0]["content"]) == {"ok": False, "error": "unknown field: bogus"}

    assert await repo.get_form_answers(session.call.id, form.form_id) == {"full_name": "Ana"}
    # The system prompt now includes the saved answer.
    assert "Form answers:" in llm.calls[2]["system"]
    assert "- full_name: Ana" in llm.calls[2]["system"]


async def test_max_tool_rounds_returns_fallback(repo, settings_factory):
    settings = settings_factory()
    llm = FakeLLM(
        [
            LLMReply(None, [ToolCall(f"c{i}", "lookup_caller", {"phone": CALLER_PHONE})])
            for i in range(10)
        ]
    )
    session = await make_session(repo, settings, llm)

    reply = await session.respond("hello?")

    assert reply == FALLBACK_TOOL_LIMIT
    assert len(llm.calls) == MAX_TOOL_ROUNDS == 4
    assert session.messages[-1] == {"role": "assistant", "content": FALLBACK_TOOL_LIMIT}
    assert sum(1 for m in session.messages if m["role"] == "tool") == 4


async def test_empty_llm_reply_returns_fallback_and_llm_error_in_respond(repo, settings_factory):
    settings = settings_factory()
    llm = FakeLLM([LLMReply(None, [])])
    session = await make_session(repo, settings, llm)
    assert await session.respond("hello") == FALLBACK_EMPTY
    assert session.messages[-1] == {"role": "assistant", "content": FALLBACK_EMPTY}

    raising = _RaisingLLM()
    session2 = await make_session(repo, settings, raising)
    with pytest.raises(LLMError):
        await session2.respond("hello")
    assert raising.calls == 1


async def test_whitespace_reply_returns_fallback_and_text_is_trimmed(repo, settings_factory):
    settings = settings_factory()
    llm = FakeLLM([LLMReply("  Hello there.  ", []), LLMReply("   \n ", [])])
    session = await make_session(repo, settings, llm)

    assert await session.respond("hi") == "Hello there."
    assert session.messages[-1] == {"role": "assistant", "content": "Hello there."}

    assert await session.respond("again") == FALLBACK_EMPTY
    assert session.messages[-1] == {"role": "assistant", "content": FALLBACK_EMPTY}


async def test_respond_executes_multiple_tool_calls_in_one_reply(repo, settings_factory):
    settings = settings_factory()
    form = load_form(SAMPLE_FORM_PATH)
    llm = FakeLLM(
        [
            LLMReply(
                "Let me note that.",
                [
                    ToolCall(
                        "c1",
                        "record_form_answer",
                        {"field_key": "full_name", "answer": "Ana"},
                    ),
                    ToolCall("c2", "transfer_to_human", {"reason": "asked for a person"}),
                ],
            ),
            LLMReply("Connecting you now.", []),
        ]
    )
    session = await make_session(repo, settings, llm, form)

    assert await session.respond("Connect me to a person") == "Connecting you now."
    second_messages = llm.calls[1]["messages"]
    assistant = second_messages[1]
    assert [tc["id"] for tc in assistant["tool_calls"]] == ["c1", "c2"]
    assert assistant["content"] == "Let me note that."
    tool_results = [m for m in second_messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_results] == ["c1", "c2"]

    call = await repo.get_call(session.call.id)
    assert call is not None
    assert call.transfer_requested is True
    assert await repo.get_form_answers(session.call.id, form.form_id) == {"full_name": "Ana"}


async def test_drop_dangling_tool_calls_sanitizes_history(repo, settings_factory):
    session = await make_session(repo, settings_factory(), FakeLLM())
    tool_call = {"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{}"}}

    # Incomplete tool results after an assistant tool_calls message are dropped.
    session.messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [tool_call, {**tool_call, "id": "c2"}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "{}"},
    ]
    session.drop_dangling_tool_calls()
    assert session.messages == [{"role": "user", "content": "hi"}]

    # A trailing assistant tool_calls message with no results at all is dropped.
    session.messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": [tool_call]},
    ]
    session.drop_dangling_tool_calls()
    assert session.messages == [{"role": "user", "content": "hi"}]

    # Orphan trailing tool messages without a preceding tool_calls message are dropped.
    session.messages = [
        {"role": "user", "content": "hi"},
        {"role": "tool", "tool_call_id": "c1", "content": "{}"},
    ]
    session.drop_dangling_tool_calls()
    assert session.messages == [{"role": "user", "content": "hi"}]

    # Complete tool results are kept untouched.
    complete = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": [tool_call]},
        {"role": "tool", "tool_call_id": "c1", "content": "{}"},
    ]
    session.messages = list(complete)
    session.drop_dangling_tool_calls()
    assert session.messages == complete

    # Regular history is untouched.
    regular = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]
    session.messages = list(regular)
    session.drop_dangling_tool_calls()
    assert session.messages == regular


class _PoisoningRepo(Repo):
    """Simulates a tool whose failed flush leaves the shared session needing rollback."""

    async def upsert_lead(self, call_id: str, fields: dict[str, Any]) -> Lead:
        self.session.add(OptOut(phone="+15550001111", reason="dup"))
        self.session.add(OptOut(phone="+15550001111", reason="dup"))
        await self.session.flush()
        return await super().upsert_lead(call_id, fields)


async def test_tool_db_failure_rolls_back_session_so_agent_keeps_working(
    sessionmaker, settings_factory
):
    settings = settings_factory()
    async with sessionmaker() as setup_session:
        setup_repo = Repo(setup_session)
        created = await setup_repo.create_call("inbound", CALLER_PHONE, "+15550100000")
        call_id = created.id
    # Load the call in its own short-lived session and let it detach, mirroring
    # the relay (the WS handler's Call is not attached to the agent's session).
    async with sessionmaker() as load_session:
        call = await Repo(load_session).get_call(call_id)
    assert call is not None

    async with sessionmaker() as agent_db_session:
        poisoned = _PoisoningRepo(agent_db_session)
        ctx = ToolContext(
            call_id=call.id,
            repo=poisoned,
            settings=settings,
            caller_phone=call.from_number,
        )
        llm = FakeLLM(
            [
                LLMReply(
                    None,
                    [ToolCall("c1", "qualify_lead", {"full_name": "Ana", "phone": CALLER_PHONE})],
                ),
                LLMReply("Thanks, Ana. Someone will call you.", []),
                LLMReply(
                    None,
                    [ToolCall("c2", "qualify_lead", {"full_name": "Ana", "phone": CALLER_PHONE})],
                ),
                LLMReply("Yes, I'm still here.", []),
            ]
        )
        session = AgentSession(call, poisoned, llm, settings, ctx)

        first = await session.respond("Hi")
        assert first == "Thanks, Ana. Someone will call you."
        assert len(llm.calls) == 2
        # The failed tool's error was reported to the LLM as JSON, not raised.
        tool_messages = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"]
        assert len(tool_messages) == 1
        tool_result = json.loads(tool_messages[0]["content"])
        assert tool_result["ok"] is False
        assert "tool failed" in tool_result["error"]

        calls_before_second_turn = len(llm.calls)
        second = await session.respond("still there?")
        assert second == "Yes, I'm still here."
        assert len(llm.calls) - calls_before_second_turn >= 2
        assert await poisoned.get_lead(call_id) is None


async def test_system_prompt_without_form_and_with_collected_lead(repo, settings_factory):
    settings = settings_factory()
    session = await make_session(repo, settings, FakeLLM())

    prompt = await session.system_prompt()
    assert "BrightPath Home Care" in prompt
    assert "Maya" in prompt
    assert f"Caller phone: {CALLER_PHONE}" in prompt
    assert "Collected so far:" in prompt
    assert "Lead: none yet." in prompt
    assert "transfer_to_human" in prompt
    assert "alert_team" in prompt
    assert "Form fields" not in prompt

    await repo.upsert_lead(
        session.call.id, {"full_name": "Ana", "phone": CALLER_PHONE, "urgency": "high"}
    )
    prompt = await session.system_prompt()
    assert "full_name=Ana" in prompt
    assert "urgency=high" in prompt

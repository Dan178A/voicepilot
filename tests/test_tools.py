"""Tests for agent tools: lead scoring, schemas and execute_tool (spec §7)."""

import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from voicepilot.config import Settings
from voicepilot.db import init_db, make_engine, make_sessionmaker
from voicepilot.followups import FollowupService, is_within_calling_window
from voicepilot.forms import SAMPLE_FORM_PATH, load_form
from voicepilot.models import Alert, FollowUp
from voicepilot.repo import Repo
from voicepilot.timeutil import ensure_utc, utcnow
from voicepilot.tools import TOOL_SCHEMAS, ToolContext, execute_tool, lead_score
from voicepilot.twilio_client import FakeTwilioClient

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
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'tools.db'}")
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


@pytest_asyncio.fixture
async def call(repo: Repo):
    return await repo.create_call("inbound", CALLER_PHONE, "+15550100000")


def make_ctx(repo: Repo, settings: Settings, call_id: str, **overrides: Any) -> ToolContext:
    values: dict[str, Any] = {
        "call_id": call_id,
        "repo": repo,
        "settings": settings,
        "caller_phone": CALLER_PHONE,
    }
    values.update(overrides)
    return ToolContext(**values)


def parse(raw: str) -> dict[str, Any]:
    assert isinstance(raw, str)
    parsed = json.loads(raw)
    assert isinstance(parsed, dict)
    return parsed


# --- lead_score -------------------------------------------------------------


def test_lead_score_full_fields_is_qualified_with_100():
    fields = {
        "full_name": "A",
        "phone": "+1",
        "care_needs": "x",
        "state": "FL",
        "zip": "33101",
        "urgency": "high",
    }
    assert lead_score(fields) == (True, 100)


def test_lead_score_without_urgency_is_not_qualified():
    fields = {"full_name": "A", "phone": "+1", "care_needs": "x", "state": "FL", "zip": "33101"}
    assert lead_score(fields) == (False, 90)


def test_lead_score_urgency_none_is_not_qualified():
    fields = {
        "full_name": "A",
        "phone": "+1",
        "care_needs": "x",
        "state": "FL",
        "zip": "33101",
        "urgency": "none",
    }
    assert lead_score(fields) == (False, 90)


def test_lead_score_partial_fields_and_urgency_levels():
    assert lead_score({}) == (False, 0)
    assert lead_score({"state": "FL"}) == (False, 15)
    assert lead_score({"zip": "33101", "urgency": "medium"}) == (False, 25)
    assert lead_score({"urgency": "low"}) == (False, 0)
    assert lead_score({"full_name": "A", "phone": "+1", "care_needs": "x", "urgency": "low"}) == (
        True,
        60,
    )
    # A missing required field keeps the lead unqualified even with high urgency.
    assert lead_score({"full_name": "A", "phone": "+1", "urgency": "high"}) == (False, 50)
    # Empty strings count as absent.
    assert lead_score({"full_name": "", "phone": "+1", "care_needs": "x", "urgency": "high"}) == (
        False,
        50,
    )


# --- TOOL_SCHEMAS -----------------------------------------------------------


def test_tool_schemas_names_and_shape():
    names = [schema["function"]["name"] for schema in TOOL_SCHEMAS]
    assert names == TOOL_NAMES
    for schema in TOOL_SCHEMAS:
        assert schema["type"] == "function"
        function = schema["function"]
        assert isinstance(function["description"], str) and function["description"]
        params = function["parameters"]
        assert params["type"] == "object"
        properties = params["properties"]
        assert isinstance(properties, dict)
        assert set(params["required"]) <= set(properties)


def test_tool_schemas_parameters_match_argument_models():
    by_name = {s["function"]["name"]: s["function"]["parameters"] for s in TOOL_SCHEMAS}
    assert by_name["lookup_caller"]["required"] == ["phone"]
    assert set(by_name["lookup_caller"]["properties"]) == {"phone"}

    qualify = by_name["qualify_lead"]
    assert set(qualify["properties"]) == {
        "full_name",
        "phone",
        "relationship",
        "care_needs",
        "state",
        "zip",
        "urgency",
        "consent",
    }
    assert qualify["required"] == []
    assert qualify["properties"]["urgency"]["enum"] == ["high", "medium", "low", "none"]
    assert qualify["properties"]["consent"]["type"] == "boolean"

    assert by_name["record_form_answer"]["required"] == ["field_key", "answer"]
    assert set(by_name["record_form_answer"]["properties"]) == {"field_key", "answer"}

    followup = by_name["schedule_followup"]
    assert followup["required"] == ["phone", "reason"]
    assert set(followup["properties"]) == {"phone", "reason", "due_in_hours"}
    assert followup["properties"]["due_in_hours"]["type"] == "number"

    alert = by_name["alert_team"]
    assert alert["required"] == ["message"]
    assert alert["properties"]["urgency"]["enum"] == ["high", "medium", "low"]

    assert by_name["transfer_to_human"]["required"] == ["reason"]
    assert set(by_name["transfer_to_human"]["properties"]) == {"reason"}


# --- dispatch: unknown tool & lookup_caller ---------------------------------


async def test_execute_tool_unknown_tool_returns_error_json(repo, call, settings_factory):
    ctx = make_ctx(repo, settings_factory(), call.id)
    raw = await execute_tool("nope", {}, ctx)
    assert parse(raw) == {"ok": False, "error": "unknown tool: nope"}


async def test_lookup_caller_not_found(repo, call, settings_factory):
    ctx = make_ctx(repo, settings_factory(), call.id)
    raw = await execute_tool("lookup_caller", {"phone": CALLER_PHONE}, ctx)
    assert parse(raw) == {"found": False}


async def test_lookup_caller_returns_matching_lead_fields(repo, call, settings_factory):
    other = await repo.create_call("inbound", "+15559990000", "+15550100000")
    await repo.upsert_lead(
        other.id,
        {"full_name": "Ana", "phone": CALLER_PHONE, "care_needs": "daily help", "state": "FL"},
    )
    ctx = make_ctx(repo, settings_factory(), call.id)
    raw = await execute_tool("lookup_caller", {"phone": CALLER_PHONE}, ctx)
    assert parse(raw) == {
        "found": True,
        "full_name": "Ana",
        "care_needs": "daily help",
        "state": "FL",
    }


# --- qualify_lead -----------------------------------------------------------


async def test_qualify_lead_saves_full_lead_and_returns_score(repo, call, settings_factory):
    ctx = make_ctx(repo, settings_factory(), call.id)
    args = {
        "full_name": "Ana",
        "phone": CALLER_PHONE,
        "relationship": "self",
        "care_needs": "daily help",
        "state": "FL",
        "zip": "33101",
        "urgency": "high",
        "consent": True,
        "extra_ignored": "x",
    }
    raw = await execute_tool("qualify_lead", args, ctx)
    assert parse(raw) == {"ok": True, "qualified": True, "score": 100, "missing_fields": []}

    lead = await repo.get_lead(call.id)
    assert lead is not None
    assert lead.full_name == "Ana"
    assert lead.phone == CALLER_PHONE
    assert lead.relationship == "self"
    assert lead.care_needs == "daily help"
    assert lead.state == "FL"
    assert lead.zip_code == "33101"
    assert lead.urgency == "high"
    assert lead.consent is True
    assert lead.qualified is True
    assert lead.score == 100


async def test_qualify_lead_partial_reports_missing_fields(repo, call, settings_factory):
    ctx = make_ctx(repo, settings_factory(), call.id)
    raw = await execute_tool("qualify_lead", {"full_name": "Ana", "phone": CALLER_PHONE}, ctx)
    assert parse(raw) == {
        "ok": True,
        "qualified": False,
        "score": 40,
        "missing_fields": ["care_needs", "urgency"],
    }
    lead = await repo.get_lead(call.id)
    assert lead is not None
    assert lead.full_name == "Ana"
    assert lead.qualified is False
    assert lead.score == 40


async def test_qualify_lead_with_urgency_none_is_not_qualified(repo, call, settings_factory):
    ctx = make_ctx(repo, settings_factory(), call.id)
    args = {"full_name": "Ana", "phone": CALLER_PHONE, "care_needs": "help", "urgency": "none"}
    raw = await execute_tool("qualify_lead", args, ctx)
    assert parse(raw) == {"ok": True, "qualified": False, "score": 60, "missing_fields": []}
    lead = await repo.get_lead(call.id)
    assert lead is not None
    assert lead.qualified is False
    assert lead.urgency == "none"


async def test_qualify_lead_partial_call_merges_onto_existing_lead(repo, call, settings_factory):
    ctx = make_ctx(repo, settings_factory(), call.id)
    first = parse(
        await execute_tool(
            "qualify_lead",
            {
                "full_name": "Ana",
                "phone": CALLER_PHONE,
                "relationship": "self",
                "care_needs": "daily help",
                "urgency": "high",
                "consent": True,
            },
            ctx,
        )
    )
    assert first == {"ok": True, "qualified": True, "score": 70, "missing_fields": []}

    second = parse(await execute_tool("qualify_lead", {"state": "FL", "zip": "33101"}, ctx))
    assert second == {"ok": True, "qualified": True, "score": 100, "missing_fields": []}

    lead = await repo.get_lead(call.id)
    assert lead is not None
    assert lead.full_name == "Ana"
    assert lead.phone == CALLER_PHONE
    assert lead.relationship == "self"
    assert lead.care_needs == "daily help"
    assert lead.state == "FL"
    assert lead.zip_code == "33101"
    assert lead.urgency == "high"
    assert lead.consent is True
    assert lead.qualified is True
    assert lead.score == 100


async def test_qualify_lead_partial_call_keeps_missing_fields_of_merged_state(
    repo, call, settings_factory
):
    ctx = make_ctx(repo, settings_factory(), call.id)
    await execute_tool(
        "qualify_lead", {"full_name": "Ana", "phone": CALLER_PHONE, "urgency": "high"}, ctx
    )
    second = parse(await execute_tool("qualify_lead", {"care_needs": "daily help"}, ctx))
    assert second == {"ok": True, "qualified": True, "score": 70, "missing_fields": []}
    # An explicitly supplied urgency still overrides the previously stored one.
    third = parse(await execute_tool("qualify_lead", {"urgency": "none"}, ctx))
    assert third == {"ok": True, "qualified": False, "score": 60, "missing_fields": []}
    lead = await repo.get_lead(call.id)
    assert lead is not None
    assert lead.full_name == "Ana"
    assert lead.care_needs == "daily help"
    assert lead.urgency == "none"
    assert lead.consent is False


# --- record_form_answer -----------------------------------------------------


async def test_record_form_answer_advances_progress_and_next_question(repo, call, settings_factory):
    form = load_form(SAMPLE_FORM_PATH)
    ctx = make_ctx(repo, settings_factory(), call.id, form=form)
    raw = await execute_tool("record_form_answer", {"field_key": "full_name", "answer": "Ana"}, ctx)
    assert parse(raw) == {
        "ok": True,
        "saved": True,
        "progress": "1/7",
        "next_question": "What is your date of birth?",
    }
    assert await repo.get_form_answers(call.id, form.form_id) == {"full_name": "Ana"}


async def test_record_form_answer_unknown_field_is_rejected(repo, call, settings_factory):
    form = load_form(SAMPLE_FORM_PATH)
    ctx = make_ctx(repo, settings_factory(), call.id, form=form)
    raw = await execute_tool("record_form_answer", {"field_key": "nope", "answer": "x"}, ctx)
    assert parse(raw) == {"ok": False, "error": "unknown field: nope"}
    assert await repo.get_form_answers(call.id, form.form_id) == {}


async def test_record_form_answer_without_form_returns_error(repo, call, settings_factory):
    ctx = make_ctx(repo, settings_factory(), call.id)
    raw = await execute_tool("record_form_answer", {"field_key": "full_name", "answer": "Ana"}, ctx)
    assert parse(raw) == {"ok": False, "error": "no form loaded"}


async def test_record_form_answer_completes_form_and_skips_answered_fields(
    repo, call, settings_factory
):
    form = load_form(SAMPLE_FORM_PATH)
    ctx = make_ctx(repo, settings_factory(), call.id, form=form)
    # Answered out of order: next question is still the first unanswered field.
    second = parse(
        await execute_tool(
            "record_form_answer",
            {"field_key": "date_of_birth", "answer": "1950-01-01"},
            ctx,
        )
    )
    assert second == {
        "ok": True,
        "saved": True,
        "progress": "1/7",
        "next_question": "May I start with your full name?",
    }
    result: dict[str, Any] = {}
    for field in form.fields:
        result = parse(
            await execute_tool(
                "record_form_answer",
                {"field_key": field.key, "answer": f"ans-{field.key}"},
                ctx,
            )
        )
    assert result == {"ok": True, "saved": True, "progress": "7/7", "next_question": None}
    answers = await repo.get_form_answers(call.id, form.form_id)
    assert len(answers) == 7
    assert answers["full_name"] == "ans-full_name"


# --- schedule_followup ------------------------------------------------------


async def test_schedule_followup_scheduled_with_real_service(repo, call, settings_factory):
    settings = settings_factory()
    service = FollowupService(repo, settings, FakeTwilioClient())
    ctx = make_ctx(repo, settings, call.id, followup_service=service)
    before = utcnow()
    raw = await execute_tool(
        "schedule_followup",
        {"phone": CALLER_PHONE, "reason": "call back", "due_in_hours": 3},
        ctx,
    )
    result = parse(raw)
    assert result["ok"] is True
    assert result["scheduled"] is True
    assert isinstance(result["followup_id"], int)
    due_at = datetime.fromisoformat(result["due_at"])
    assert due_at.tzinfo is not None
    assert ensure_utc(due_at) >= before + timedelta(hours=3)
    assert is_within_calling_window(due_at, settings.default_timezone) is True

    followup = await repo.get_followup(result["followup_id"])
    assert followup is not None
    assert followup.status == "scheduled"
    assert followup.phone == CALLER_PHONE
    assert followup.reason == "call back"
    assert ensure_utc(followup.due_at) == ensure_utc(due_at)


async def test_schedule_followup_defaults_to_24_hours(repo, call, settings_factory):
    settings = settings_factory()
    service = FollowupService(repo, settings, FakeTwilioClient())
    ctx = make_ctx(repo, settings, call.id, followup_service=service)
    before = utcnow()
    result = parse(
        await execute_tool("schedule_followup", {"phone": CALLER_PHONE, "reason": "later"}, ctx)
    )
    assert result["scheduled"] is True
    due_at = datetime.fromisoformat(result["due_at"])
    assert ensure_utc(due_at) >= before + timedelta(hours=24)


async def test_schedule_followup_for_opted_out_number(repo, call, settings_factory):
    settings = settings_factory()
    await repo.add_opt_out(CALLER_PHONE, "asked to stop")
    service = FollowupService(repo, settings, FakeTwilioClient())
    ctx = make_ctx(repo, settings, call.id, followup_service=service)
    raw = await execute_tool("schedule_followup", {"phone": CALLER_PHONE, "reason": "later"}, ctx)
    assert parse(raw) == {"ok": True, "scheduled": False, "reason": "opted_out"}
    rows = await repo.session.execute(select(FollowUp))
    assert list(rows.scalars().all()) == []


async def test_schedule_followup_invalid_phone_returns_error_without_row(
    repo, call, settings_factory
):
    settings = settings_factory()
    service = FollowupService(repo, settings, FakeTwilioClient())
    ctx = make_ctx(repo, settings, call.id, followup_service=service)
    raw = await execute_tool("schedule_followup", {"phone": "abc", "reason": "later"}, ctx)
    assert parse(raw) == {"ok": False, "error": "invalid phone"}
    rows = (await repo.session.execute(select(FollowUp))).scalars().all()
    assert list(rows) == []


async def test_schedule_followup_normalizes_phone_to_e164(repo, call, settings_factory):
    settings = settings_factory()
    service = FollowupService(repo, settings, FakeTwilioClient())
    ctx = make_ctx(repo, settings, call.id, followup_service=service)
    raw = await execute_tool(
        "schedule_followup", {"phone": "(305) 555-0123", "reason": "callback"}, ctx
    )
    result = parse(raw)
    assert result["ok"] is True
    assert result["scheduled"] is True
    followup = await repo.get_followup(result["followup_id"])
    assert followup is not None
    assert followup.phone == "+13055550123"


async def test_lookup_caller_normalizes_phone_and_rejects_invalid(repo, call, settings_factory):
    other = await repo.create_call("inbound", "+13055550123", "+15550100000")
    await repo.upsert_lead(other.id, {"full_name": "Ana", "phone": "+13055550123"})
    ctx = make_ctx(repo, settings_factory(), call.id)
    found = parse(await execute_tool("lookup_caller", {"phone": "(305) 555-0123"}, ctx))
    assert found["found"] is True
    assert found["full_name"] == "Ana"
    assert parse(await execute_tool("lookup_caller", {"phone": "abc"}, ctx)) == {
        "ok": False,
        "error": "invalid phone",
    }


async def test_qualify_lead_normalizes_phone_and_rejects_invalid(repo, call, settings_factory):
    ctx = make_ctx(repo, settings_factory(), call.id)
    invalid = parse(await execute_tool("qualify_lead", {"full_name": "Ana", "phone": "abc"}, ctx))
    assert invalid == {"ok": False, "error": "invalid phone"}
    assert await repo.get_lead(call.id) is None

    ok = parse(
        await execute_tool("qualify_lead", {"full_name": "Ana", "phone": "(305) 555-0123"}, ctx)
    )
    assert ok["ok"] is True
    lead = await repo.get_lead(call.id)
    assert lead is not None
    assert lead.phone == "+13055550123"


async def test_schedule_followup_without_service_returns_error(repo, call, settings_factory):
    ctx = make_ctx(repo, settings_factory(), call.id)
    raw = await execute_tool("schedule_followup", {"phone": CALLER_PHONE, "reason": "later"}, ctx)
    assert parse(raw) == {"ok": False, "error": "followups unavailable"}


# --- alert_team -------------------------------------------------------------


async def test_alert_team_with_sink_marks_alert_sent(repo, call, settings_factory):
    seen: list[Alert] = []

    async def sink(alert: Alert) -> bool:
        seen.append(alert)
        return True

    ctx = make_ctx(repo, settings_factory(), call.id, alert_sink=sink)
    result = parse(
        await execute_tool("alert_team", {"message": "Caller fell", "urgency": "high"}, ctx)
    )
    assert result["ok"] is True
    assert result["sent"] is True
    assert isinstance(result["alert_id"], int)
    assert len(seen) == 1
    assert seen[0].id == result["alert_id"]
    assert seen[0].kind == "urgent_help"
    assert seen[0].message == "Caller fell"

    alerts = await repo.list_alerts(call.id)
    assert len(alerts) == 1
    assert alerts[0].status == "sent"
    assert alerts[0].sent_at is not None


async def test_alert_team_without_sink_keeps_alert_pending(repo, call, settings_factory):
    ctx = make_ctx(repo, settings_factory(), call.id)
    result = parse(await execute_tool("alert_team", {"message": "Need help"}, ctx))
    assert result["ok"] is True
    assert result["sent"] is False
    alerts = await repo.list_alerts(call.id)
    assert len(alerts) == 1
    assert alerts[0].status == "pending"
    assert alerts[0].sent_at is None


async def test_alert_team_sink_failure_keeps_alert_pending(repo, call, settings_factory):
    async def sink(alert: Alert) -> bool:
        return False

    ctx = make_ctx(repo, settings_factory(), call.id, alert_sink=sink)
    result = parse(await execute_tool("alert_team", {"message": "Need help"}, ctx))
    assert result["ok"] is True
    assert result["sent"] is False
    alerts = await repo.list_alerts(call.id)
    assert alerts[0].status == "pending"
    assert alerts[0].sent_at is None


# --- transfer_to_human ------------------------------------------------------


async def test_transfer_to_human_marks_call_transfer_requested(repo, call, settings_factory):
    ctx = make_ctx(repo, settings_factory(), call.id)
    raw = await execute_tool("transfer_to_human", {"reason": "asked for a person"}, ctx)
    assert parse(raw) == {"ok": True, "transfer": "requested"}
    updated = await repo.get_call(call.id)
    assert updated is not None
    assert updated.transfer_requested is True
    assert updated.handoff_reason == "asked for a person"


# --- errors -----------------------------------------------------------------


async def test_invalid_arguments_return_error_json_without_raising(repo, call, settings_factory):
    ctx = make_ctx(repo, settings_factory(), call.id)

    bad_urgency = parse(
        await execute_tool("qualify_lead", {"full_name": "Ana", "urgency": "banana"}, ctx)
    )
    assert bad_urgency["ok"] is False
    assert "urgency" in bad_urgency["error"]
    assert await repo.get_lead(call.id) is None

    missing = parse(await execute_tool("record_form_answer", {}, ctx))
    assert missing["ok"] is False
    assert "field_key" in missing["error"]

    bad_hours = parse(
        await execute_tool(
            "schedule_followup", {"phone": "x", "reason": "y", "due_in_hours": "soon"}, ctx
        )
    )
    assert bad_hours["ok"] is False

    bad_alert = parse(await execute_tool("alert_team", {"message": "hi", "urgency": "banana"}, ctx))
    assert bad_alert["ok"] is False

    missing_reason = parse(await execute_tool("transfer_to_human", {}, ctx))
    assert missing_reason["ok"] is False


async def test_repo_exception_returns_tool_failed_error(repo, call, settings_factory, monkeypatch):
    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(repo, "upsert_lead", boom)
    ctx = make_ctx(repo, settings_factory(), call.id)
    raw = await execute_tool("qualify_lead", {"full_name": "Ana", "phone": CALLER_PHONE}, ctx)
    assert parse(raw) == {"ok": False, "error": "tool failed: db down"}

"""Tests for post-call outcome extraction and finalization (spec §10)."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from voicepilot.db import init_db, make_engine, make_sessionmaker
from voicepilot.llm import FakeLLM, LLMError, LLMReply
from voicepilot.postcall import (
    SUMMARY_SYSTEM,
    CallOutcome,
    fallback_outcome,
    finalize_call,
    parse_outcome,
)
from voicepilot.repo import Repo
from voicepilot.webhooks import WebhookDispatcher

VALID = {
    "intent": "new_lead",
    "summary": "Ana needs help",
    "outcome": "qualified",
    "urgency": "high",
    "needs_followup": True,
    "key_points": ["k"],
    "red_flags": [],
}


@pytest_asyncio.fixture
async def db_engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'postcall.db'}")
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


async def _noop_sleep(seconds: float) -> None:
    return None


class _RaisingLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMReply:
        self.calls += 1
        raise LLMError("upstream down")


def test_parse_outcome_finds_json_in_code_fence_and_rejects_invalid():
    fenced = "Here is the result:\n```json\n" + json.dumps(VALID) + "\n```\nDone."
    outcome = parse_outcome(fenced)
    assert outcome is not None
    assert outcome.intent == "new_lead"
    assert outcome.summary == "Ana needs help"
    assert outcome.outcome == "qualified"
    assert outcome.urgency == "high"
    assert outcome.needs_followup is True
    assert outcome.key_points == ["k"]
    assert outcome.red_flags == []

    assert parse_outcome("not json at all") is None
    assert parse_outcome("") is None
    assert parse_outcome(json.dumps({**VALID, "outcome": "maybe"})) is None
    assert parse_outcome(json.dumps({**VALID, "extra": "nope"})) is None
    assert parse_outcome('{"intent": "new_lead", "outcome": "maybe"}') is None

    minimal = {
        "intent": "general_question",
        "summary": "Asked about hours.",
        "outcome": "information_only",
        "urgency": "low",
        "needs_followup": False,
    }
    parsed = parse_outcome(json.dumps(minimal))
    assert parsed is not None
    assert parsed.key_points == []
    assert parsed.red_flags == []


def test_summary_system_enumerates_schema():
    assert "JSON object" in SUMMARY_SYSTEM
    for token in (
        "new_lead",
        "existing_client",
        "follow_up",
        "general_question",
        "complaint",
        "other",
        "qualified",
        "callback_requested",
        "transferred",
        "information_only",
        "not_qualified",
        "voicemail",
        "unknown",
        "needs_followup",
        "key_points",
        "red_flags",
    ):
        assert token in SUMMARY_SYSTEM


async def test_finalize_call_uses_llm_and_is_idempotent(repo, settings_factory):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    settings = settings_factory(client_webhook_url="https://crm.test/hook")
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    await repo.add_turn(call.id, "caller", "I need help for my mom")
    await repo.add_turn(call.id, "assistant", "I can help with that.")
    llm = FakeLLM([LLMReply(json.dumps(VALID), [])])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        dispatcher = WebhookDispatcher(repo, settings, http, sleep=_noop_sleep)
        outcome = await finalize_call(call.id, repo, llm, dispatcher)

        assert outcome is not None
        assert outcome == CallOutcome.model_validate(VALID)
        stored = await repo.get_call(call.id)
        assert stored is not None
        assert stored.outcome_json == VALID
        assert stored.summary == "Ana needs help"

        deliveries = await repo.list_deliveries(call.id)
        assert len(deliveries) == 1
        assert deliveries[0].status == "sent"
        assert len(seen) == 1

        assert len(llm.calls) == 1
        assert llm.calls[0]["system"] == SUMMARY_SYSTEM
        assert llm.calls[0]["tools"] == []
        assert llm.calls[0]["messages"] == [
            {
                "role": "user",
                "content": ("caller: I need help for my mom\nassistant: I can help with that."),
            }
        ]

        second = await finalize_call(call.id, repo, llm, dispatcher)
        assert second == outcome
        assert len(llm.calls) == 1
        assert len(seen) == 1
        assert len(await repo.list_deliveries(call.id)) == 1

        assert await finalize_call("does-not-exist", repo, llm, dispatcher) is None


async def test_finalize_falls_back_when_llm_fails_or_returns_garbage(repo, settings_factory):
    settings = settings_factory()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200))
    ) as http:
        dispatcher = WebhookDispatcher(repo, settings, http, sleep=_noop_sleep)

        # Garbage text from the LLM -> deterministic fallback.
        call = await repo.create_call("inbound", "+15551230001", "+15550100000")
        await repo.add_turn(call.id, "caller", "hello")
        await repo.add_turn(call.id, "assistant", "Hi, how can I help?")
        llm = FakeLLM([LLMReply("not json", [])])
        outcome = await finalize_call(call.id, repo, llm, dispatcher)
        assert outcome is not None
        assert outcome.intent == "other"
        assert outcome.outcome == "unknown"
        assert outcome.urgency == "none"
        assert outcome.needs_followup is False
        assert outcome.summary == "Hi, how can I help?"
        assert outcome.key_points == []
        assert outcome.red_flags == []
        stored = await repo.get_call(call.id)
        assert stored is not None
        assert stored.summary == "Hi, how can I help?"
        assert stored.outcome_json is not None
        assert stored.outcome_json["outcome"] == "unknown"
        assert await repo.list_deliveries(call.id) == []

        # Summary is truncated to the last 280 chars of the last assistant turn.
        long_call = await repo.create_call("inbound", "+15551230001", "+15550100000")
        await repo.add_turn(long_call.id, "assistant", "x" * 300)
        long_outcome = await finalize_call(long_call.id, repo, FakeLLM(), dispatcher)
        assert long_outcome is not None
        assert long_outcome.summary == "x" * 280

        # Transfer requested -> fallback outcome "transferred".
        transfer_call = await repo.create_call("inbound", "+15551230001", "+15550100000")
        await repo.add_turn(transfer_call.id, "assistant", "Connecting you now.")
        await repo.set_transfer_requested(transfer_call.id, "caller asked for a human")
        transfer_outcome = await finalize_call(
            transfer_call.id,
            repo,
            FakeLLM([LLMReply("still not json", [])]),
            dispatcher,
        )
        assert transfer_outcome is not None
        assert transfer_outcome.outcome == "transferred"
        assert transfer_outcome.summary == "Connecting you now."

        # No turns -> fixed summary, no LLM call.
        empty_call = await repo.create_call("inbound", "+15551230001", "+15550100000")
        empty_llm = FakeLLM()
        empty_outcome = await finalize_call(empty_call.id, repo, empty_llm, dispatcher)
        assert empty_outcome is not None
        assert empty_outcome.intent == "other"
        assert empty_outcome.outcome == "unknown"
        assert empty_outcome.urgency == "none"
        assert empty_outcome.needs_followup is False
        assert empty_outcome.summary == "No conversation content was recorded."
        assert empty_llm.calls == []

        # LLM exception -> fallback outcome persisted.
        error_call = await repo.create_call("inbound", "+15551230001", "+15550100000")
        await repo.add_turn(error_call.id, "assistant", "Fallback text.")
        raising = _RaisingLLM()
        error_outcome = await finalize_call(error_call.id, repo, raising, dispatcher)
        assert raising.calls == 1
        assert error_outcome is not None
        assert error_outcome.outcome == "unknown"
        assert error_outcome.summary == "Fallback text."
        stored_error = await repo.get_call(error_call.id)
        assert stored_error is not None
        assert stored_error.outcome_json is not None
        assert stored_error.summary == "Fallback text."


async def test_fallback_outcome_uses_call_flag_not_status(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    await repo.update_call_status(call.id, "transferred")
    turns = await repo.list_turns(call.id)
    # transfer_requested is False even though status is "transferred".
    outcome = fallback_outcome(turns, call)
    assert outcome.outcome == "unknown"
    assert outcome.summary == "Call completed."


async def test_concurrent_finalization_calls_llm_and_delivers_once(sessionmaker, settings_factory):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    settings = settings_factory(client_webhook_url="https://crm.test/hook")
    async with sessionmaker() as setup_session:
        setup_repo = Repo(setup_session)
        call = await setup_repo.create_call("inbound", "+15551230001", "+15550100000")
        await setup_repo.add_turn(call.id, "caller", "I need help for my mom")
        await setup_repo.add_turn(call.id, "assistant", "I can help with that.")
        call_id = call.id

    llm = FakeLLM([LLMReply(json.dumps(VALID), [])], delay=0.2)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        dispatcher = WebhookDispatcher(sessionmaker, settings, http, sleep=_noop_sleep)

        async def run() -> CallOutcome | None:
            async with sessionmaker() as session:
                return await finalize_call(call_id, Repo(session), llm, dispatcher)

        results = await asyncio.gather(run(), run())

    winners = [result for result in results if result is not None]
    assert len(winners) == 1
    assert winners[0] == CallOutcome.model_validate(VALID)
    assert len(llm.calls) == 1
    assert len(seen) == 1

    async with sessionmaker() as session:
        repo = Repo(session)
        stored = await repo.get_call(call_id)
        assert stored is not None
        assert stored.outcome_json == VALID
        assert stored.summary == "Ana needs help"
        deliveries = await repo.list_deliveries(call_id)
    assert len(deliveries) == 1
    assert deliveries[0].status == "sent"


class _FailOnceSetOutcomeRepo(Repo):
    """Simulates a failure (e.g. DB hiccup) after the finalization claim is won."""

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)
        self.fail_next = True

    async def set_outcome(self, call_id: str, summary: str, outcome: dict[str, Any]) -> Any:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("db hiccup")
        return await super().set_outcome(call_id, summary, outcome)


async def test_finalize_releases_claim_when_finalization_fails(sessionmaker, settings_factory):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    settings = settings_factory(client_webhook_url="https://crm.test/hook")
    async with sessionmaker() as session:
        repo = Repo(session)
        call = await repo.create_call("inbound", "+15551230001", "+15550100000")
        await repo.add_turn(call.id, "caller", "I need help for my mom")
        await repo.add_turn(call.id, "assistant", "I can help with that.")
        call_id = call.id

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with sessionmaker() as session:
            failing_repo = _FailOnceSetOutcomeRepo(session)
            dispatcher = WebhookDispatcher(failing_repo, settings, http, sleep=_noop_sleep)
            with pytest.raises(RuntimeError, match="db hiccup"):
                await finalize_call(
                    call_id,
                    failing_repo,
                    FakeLLM([LLMReply(json.dumps(VALID), [])]),
                    dispatcher,
                )

    # The pending claim was released: outcome_json is NULL again and nothing
    # was delivered.
    async with sessionmaker() as session:
        stored = await Repo(session).get_call(call_id)
        assert stored is not None
        assert stored.outcome_json is None
        assert await Repo(session).list_deliveries(call_id) == []
    assert seen == []

    # A later finalization succeeds normally.
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with sessionmaker() as session:
            repo = Repo(session)
            dispatcher = WebhookDispatcher(repo, settings, http, sleep=_noop_sleep)
            outcome = await finalize_call(
                call_id, repo, FakeLLM([LLMReply(json.dumps(VALID), [])]), dispatcher
            )

    assert outcome == CallOutcome.model_validate(VALID)
    async with sessionmaker() as session:
        stored = await Repo(session).get_call(call_id)
        assert stored is not None
        assert stored.outcome_json == VALID
        deliveries = await Repo(session).list_deliveries(call_id)
    assert len(deliveries) == 1
    assert deliveries[0].status == "sent"
    assert len(seen) == 1


async def test_finalize_returns_none_while_finalization_is_claimed(sessionmaker, settings_factory):
    settings = settings_factory()

    async with sessionmaker() as session:
        repo = Repo(session)
        call = await repo.create_call("inbound", "+15551230001", "+15550100000")
        await repo.add_turn(call.id, "assistant", "Hello")
        # The claim is an atomic conditional UPDATE: only the first wins.
        assert await repo.claim_finalization(call.id) is True
        assert await repo.claim_finalization(call.id) is False
        call_id = call.id

    llm = FakeLLM([LLMReply(json.dumps(VALID), [])])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200))
    ) as http:
        dispatcher = WebhookDispatcher(sessionmaker, settings, http, sleep=_noop_sleep)
        async with sessionmaker() as session:
            outcome = await finalize_call(call_id, Repo(session), llm, dispatcher)

    assert outcome is None
    assert llm.calls == []
    async with sessionmaker() as session:
        stored = await Repo(session).get_call(call_id)
        assert stored is not None
        assert stored.outcome_json == {"_pending": True}

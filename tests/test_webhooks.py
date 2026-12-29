"""Tests for signed outbound webhooks: call.completed and alert.created (spec §10)."""

import json
from collections.abc import AsyncIterator

import httpx
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from voicepilot.db import init_db, make_engine, make_sessionmaker
from voicepilot.models import WebhookDelivery
from voicepilot.repo import Repo
from voicepilot.security import verify_signature
from voicepilot.webhooks import MAX_WEBHOOK_ATTEMPTS, WebhookDispatcher


@pytest_asyncio.fixture
async def db_engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'webhooks.db'}")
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


async def test_deliver_call_completed_signs_and_skips_duplicates(repo, settings_factory):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    settings = settings_factory(client_webhook_url="https://crm.test/hook")
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    updated = await repo.set_outcome(call.id, "Ana needs help", {"outcome": "qualified"})
    assert updated is not None

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        dispatcher = WebhookDispatcher(repo, settings, http, sleep=_noop_sleep)
        delivery = await dispatcher.deliver_call_completed(updated)

        assert delivery is not None
        assert delivery.status == "sent"
        assert delivery.attempts == 1
        assert delivery.last_status_code == 200
        assert delivery.last_error is None
        assert delivery.delivered_at is not None
        assert len(seen) == 1

        request = seen[0]
        assert request.method == "POST"
        assert str(request.url) == "https://crm.test/hook"
        assert request.headers["X-VoicePilot-Event"] == "call.completed"
        assert request.headers["X-VoicePilot-Delivery"] == str(delivery.id)
        assert request.headers["Content-Type"] == "application/json"
        assert (
            verify_signature(
                settings.webhook_signing_secret,
                request.content,
                request.headers["X-VoicePilot-Signature"],
            )
            is True
        )
        assert json.loads(request.content) == {
            "event": "call.completed",
            "call_id": updated.id,
            "from_number": "+15551230001",
            "summary": "Ana needs help",
            "outcome": {"outcome": "qualified"},
        }

        again = await dispatcher.deliver_call_completed(updated)
        assert again is not None
        assert again.id == delivery.id
        assert again.status == "sent"
        assert len(seen) == 1
        assert len(await repo.list_deliveries(updated.id)) == 1


async def test_deliver_retries_5xx_then_succeeds(repo, settings_factory):
    statuses = [500, 500, 200]
    seen: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(statuses[len(seen) - 1])

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    settings = settings_factory(client_webhook_url="https://crm.test/hook")
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        dispatcher = WebhookDispatcher(repo, settings, http, sleep=fake_sleep)
        delivery = await dispatcher.deliver_call_completed(call)

    assert delivery is not None
    assert delivery.status == "sent"
    assert delivery.attempts == 3
    assert delivery.last_status_code == 200
    assert delivery.last_error is None
    assert delivery.delivered_at is not None
    assert len(seen) == 3
    assert sleeps == [0.5, 1.0]

    stored = await repo.get_delivery_by_key(f"call.completed:{call.id}")
    assert stored is not None
    assert stored.status == "sent"
    assert stored.attempts == 3


async def test_deliver_retries_429_and_transport_errors_then_fails(repo, settings_factory):
    seen: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(429)
        raise httpx.ConnectError("boom", request=request)

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    settings = settings_factory(client_webhook_url="https://crm.test/hook")
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        dispatcher = WebhookDispatcher(repo, settings, http, sleep=fake_sleep)
        delivery = await dispatcher.deliver_call_completed(call)

    assert delivery is not None
    assert delivery.status == "failed"
    assert delivery.attempts == MAX_WEBHOOK_ATTEMPTS == 3
    assert delivery.last_status_code is None
    assert delivery.last_error is not None
    assert delivery.delivered_at is None
    assert len(seen) == 3
    assert sleeps == [0.5, 1.0]


async def test_deliver_4xx_fails_without_retry(repo, settings_factory):
    seen: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(400)

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    settings = settings_factory(client_webhook_url="https://crm.test/hook")
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        dispatcher = WebhookDispatcher(repo, settings, http, sleep=fake_sleep)
        delivery = await dispatcher.deliver_call_completed(call)

    assert delivery is not None
    assert delivery.status == "failed"
    assert delivery.attempts == 1
    assert delivery.last_status_code == 400
    assert delivery.last_error == "HTTP 400"
    assert delivery.delivered_at is None
    assert len(seen) == 1
    assert sleeps == []

    stored = await repo.get_delivery_by_key(f"call.completed:{call.id}")
    assert stored is not None
    assert stored.status == "failed"


async def test_deliver_returns_none_without_url_and_alert_delivery(repo, settings_factory):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    alert = await repo.create_alert(call.id, "urgent_help", "Caller needs help")

    # Empty URLs: no delivery row for calls, alert stays pending.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200))
    ) as http:
        settings = settings_factory()
        dispatcher = WebhookDispatcher(repo, settings, http, sleep=_noop_sleep)
        assert await dispatcher.deliver_call_completed(call) is None
        assert await repo.list_deliveries(call.id) == []
        assert await dispatcher.deliver_alert(alert) is False

    alerts = await repo.list_alerts(call.id)
    assert alerts[0].status == "pending"
    assert alerts[0].sent_at is None

    # Failing alert webhook marks the alert failed without retrying.
    failed_seen: list[httpx.Request] = []

    def failing_handler(request: httpx.Request) -> httpx.Response:
        failed_seen.append(request)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as http:
        settings = settings_factory(alerts_webhook_url="https://alerts.test/hook")
        dispatcher = WebhookDispatcher(repo, settings, http, sleep=_noop_sleep)
        assert await dispatcher.deliver_alert(alert) is False

    assert len(failed_seen) == 1
    alerts = await repo.list_alerts(call.id)
    assert alerts[0].status == "failed"
    assert alerts[0].sent_at is None

    # Successful alert delivery signs the body and marks the alert sent.
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        settings = settings_factory(alerts_webhook_url="https://alerts.test/hook")
        dispatcher = WebhookDispatcher(repo, settings, http, sleep=_noop_sleep)
        assert await dispatcher.deliver_alert(alerts[0]) is True

    alerts = await repo.list_alerts(call.id)
    assert alerts[0].status == "sent"
    assert alerts[0].sent_at is not None
    assert len(seen) == 1
    request = seen[0]
    assert str(request.url) == "https://alerts.test/hook"
    assert request.headers["X-VoicePilot-Event"] == "alert.created"
    assert request.headers["X-VoicePilot-Delivery"] == f"alert-{alert.id}"
    assert (
        verify_signature(
            settings.webhook_signing_secret,
            request.content,
            request.headers["X-VoicePilot-Signature"],
        )
        is True
    )
    assert json.loads(request.content) == {
        "event": "alert.created",
        "alert_id": alert.id,
        "call_id": call.id,
        "kind": "urgent_help",
        "message": "Caller needs help",
    }


async def test_dispatcher_accepts_sessionmaker(sessionmaker, settings_factory):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    async with sessionmaker() as session:
        repo = Repo(session)
        call = await repo.create_call("inbound", "+15551230001", "+15550100000")
        call_id = call.id

    settings = settings_factory(client_webhook_url="https://crm.test/hook")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        dispatcher = WebhookDispatcher(sessionmaker, settings, http, sleep=_noop_sleep)
        delivery = await dispatcher.deliver_call_completed(call)

    assert delivery is not None
    assert delivery.status == "sent"
    assert len(seen) == 1

    async with sessionmaker() as session:
        deliveries = await Repo(session).list_deliveries(call_id)
    assert len(deliveries) == 1
    assert deliveries[0].status == "sent"


class _HidesDeliveryOnceRepo(Repo):
    """Hides an existing delivery on the first lookup to simulate a concurrent insert."""

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)
        self._hide = True

    async def get_delivery_by_key(self, key: str) -> WebhookDelivery | None:
        if self._hide:
            self._hide = False
            return None
        return await super().get_delivery_by_key(key)


async def test_deliver_handles_concurrent_delivery_insert(sessionmaker, settings_factory):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    settings = settings_factory(client_webhook_url="https://crm.test/hook")
    async with sessionmaker() as session:
        repo = Repo(session)
        call = await repo.create_call("inbound", "+15551230001", "+15550100000")
        key = f"call.completed:{call.id}"
        # A concurrent dispatcher inserted the same idempotency key first.
        existing = await repo.create_delivery(
            call.id, "call.completed", "https://crm.test/hook", {"event": "call.completed"}, key
        )
        call_id = call.id
        existing_id = existing.id

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with sessionmaker() as session:
            dispatcher = WebhookDispatcher(
                _HidesDeliveryOnceRepo(session), settings, http, sleep=_noop_sleep
            )
            delivery = await dispatcher.deliver_call_completed(call)

    assert delivery is not None
    assert delivery.id == existing_id
    assert delivery.status == "sent"
    assert delivery.attempts == 1
    assert len(seen) == 1
    assert seen[0].headers["X-VoicePilot-Delivery"] == str(existing_id)
    async with sessionmaker() as session:
        deliveries = await Repo(session).list_deliveries(call_id)
    assert len(deliveries) == 1
    assert deliveries[0].status == "sent"

    # If the concurrent delivery was already sent, it is returned without a POST.
    async with sessionmaker() as session:
        repo = Repo(session)
        call2 = await repo.create_call("inbound", "+15551230001", "+15550100000")
        key2 = f"call.completed:{call2.id}"
        sent_row = await repo.create_delivery(
            call2.id, "call.completed", "https://crm.test/hook", {"event": "call.completed"}, key2
        )
        await repo.update_delivery(sent_row.id, status="sent", attempts=1)
        sent_id = sent_row.id

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with sessionmaker() as session:
            dispatcher = WebhookDispatcher(
                _HidesDeliveryOnceRepo(session), settings, http, sleep=_noop_sleep
            )
            again = await dispatcher.deliver_call_completed(call2)

    assert again is not None
    assert again.id == sent_id
    assert again.status == "sent"
    assert len(seen) == 1

"""Signed outbound webhooks for completed calls and alerts (spec §10)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voicepilot.config import Settings
from voicepilot.models import Alert, Call, WebhookDelivery
from voicepilot.repo import Repo
from voicepilot.security import sign_payload
from voicepilot.timeutil import utcnow

MAX_WEBHOOK_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 0.5
EVENT_CALL_COMPLETED = "call.completed"
EVENT_ALERT_CREATED = "alert.created"

Sleep = Callable[[float], Awaitable[Any]]


def _json_body(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _is_success(status_code: int) -> bool:
    return 200 <= status_code < 300


def _is_non_retryable(status_code: int) -> bool:
    """4xx responses other than 429 are permanent failures."""
    return 400 <= status_code < 500 and status_code != 429


class WebhookDispatcher:
    """Posts HMAC-signed webhooks with idempotency and retry/backoff.

    ``repo_or_sessionmaker`` may be either a ready ``Repo`` (tests, single-session
    callers) or an ``async_sessionmaker``: in the latter case every operation opens
    its own short-lived session (ruling R1, same pattern as ``FollowupService``).
    """

    def __init__(
        self,
        repo_or_sessionmaker: Repo | async_sessionmaker[AsyncSession],
        settings: Settings,
        http: httpx.AsyncClient,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._fixed_repo: Repo | None = None
        self._sessionmaker: async_sessionmaker[AsyncSession] | None = None
        if isinstance(repo_or_sessionmaker, Repo):
            self._fixed_repo = repo_or_sessionmaker
        else:
            self._sessionmaker = repo_or_sessionmaker
        self.settings = settings
        self.http = http
        self.sleep = sleep

    @asynccontextmanager
    async def _repo(self) -> AsyncIterator[Repo]:
        if self._fixed_repo is not None:
            yield self._fixed_repo
            return
        if self._sessionmaker is None:
            raise RuntimeError("WebhookDispatcher is not bound to a repository")
        async with self._sessionmaker() as session:
            yield Repo(session)

    def _headers(self, event: str, delivery_ref: str, body: bytes) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "X-VoicePilot-Event": event,
            "X-VoicePilot-Delivery": delivery_ref,
            "X-VoicePilot-Signature": sign_payload(self.settings.webhook_signing_secret, body),
        }

    async def deliver_call_completed(self, call: Call) -> WebhookDelivery | None:
        """Deliver ``call.completed``; returns ``None`` when no client URL is configured."""
        url = self.settings.client_webhook_url
        if not url:
            return None
        payload: dict[str, Any] = {
            "event": EVENT_CALL_COMPLETED,
            "call_id": call.id,
            "from_number": call.from_number,
            "summary": call.summary,
            "outcome": call.outcome_json,
        }
        key = f"call.completed:{call.id}"
        body = _json_body(payload)

        async with self._repo() as repo:
            existing = await repo.get_delivery_by_key(key)
            if existing is not None and existing.status == "sent":
                return existing
            if existing is None:
                try:
                    delivery = await repo.create_delivery(
                        call.id, EVENT_CALL_COMPLETED, url, payload, key
                    )
                except IntegrityError:
                    # Another dispatcher inserted the same idempotency key
                    # concurrently; roll back and continue with their row.
                    await repo.session.rollback()
                    delivery = await repo.get_delivery_by_key(key)
                    if delivery is None:
                        raise
                    if delivery.status == "sent":
                        return delivery
            else:
                delivery = existing

            headers = self._headers(EVENT_CALL_COMPLETED, str(delivery.id), body)
            attempts = delivery.attempts
            for attempt in range(MAX_WEBHOOK_ATTEMPTS):
                attempts += 1
                status_code: int | None = None
                error: str | None = None
                try:
                    response = await self.http.post(url, content=body, headers=headers)
                except Exception as exc:  # transport/network errors are retryable
                    error = str(exc) or type(exc).__name__
                else:
                    status_code = response.status_code
                    if _is_success(status_code):
                        updated = await repo.update_delivery(
                            delivery.id,
                            status="sent",
                            attempts=attempts,
                            last_status_code=status_code,
                            last_error=None,
                            delivered_at=utcnow(),
                        )
                        assert updated is not None
                        return updated
                    error = f"HTTP {status_code}"
                    if _is_non_retryable(status_code):
                        updated = await repo.update_delivery(
                            delivery.id,
                            status="failed",
                            attempts=attempts,
                            last_status_code=status_code,
                            last_error=error,
                        )
                        assert updated is not None
                        return updated

                is_last = attempt == MAX_WEBHOOK_ATTEMPTS - 1
                updated = await repo.update_delivery(
                    delivery.id,
                    status="failed" if is_last else "pending",
                    attempts=attempts,
                    last_status_code=status_code,
                    last_error=error,
                )
                assert updated is not None
                if is_last:
                    return updated
                await self.sleep(BACKOFF_BASE_SECONDS * 2**attempt)
            raise RuntimeError("unreachable: webhook attempt loop exhausted")

    async def deliver_alert(self, alert: Alert) -> bool:
        """Deliver ``alert.created`` once; returns ``False`` without a configured URL."""
        url = self.settings.alerts_webhook_url
        if not url:
            return False
        payload: dict[str, Any] = {
            "event": EVENT_ALERT_CREATED,
            "alert_id": alert.id,
            "call_id": alert.call_id,
            "kind": alert.kind,
            "message": alert.message,
        }
        body = _json_body(payload)
        headers = self._headers(EVENT_ALERT_CREATED, f"alert-{alert.id}", body)
        delivered = False
        try:
            response = await self.http.post(url, content=body, headers=headers)
        except Exception:
            delivered = False
        else:
            delivered = _is_success(response.status_code)

        async with self._repo() as repo:
            if delivered:
                await repo.set_alert_status(alert.id, "sent", utcnow())
            else:
                await repo.set_alert_status(alert.id, "failed")
        return delivered

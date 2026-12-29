"""Twilio Voice REST client abstraction for outbound calls."""

from __future__ import annotations

import asyncio
from typing import Any, Protocol

from twilio.rest import Client as TwilioSdkClient


class TwilioClient(Protocol):
    async def start_call(
        self, to: str, from_: str, answer_url: str, status_callback_url: str
    ) -> str: ...


class TwilioRestClient:
    """Real Twilio client; the SDK client is created lazily on first use."""

    def __init__(self, account_sid: str, auth_token: str) -> None:
        self.account_sid = account_sid
        self.auth_token = auth_token
        self._client: Any = None

    def _sdk(self) -> Any:
        if self._client is None:
            self._client = TwilioSdkClient(self.account_sid, self.auth_token)
        return self._client

    async def start_call(
        self, to: str, from_: str, answer_url: str, status_callback_url: str
    ) -> str:
        call = await asyncio.to_thread(
            self._sdk().calls.create,
            to=to,
            from_=from_,
            url=answer_url,
            status_callback=status_callback_url,
        )
        return str(call.sid)


class FakeTwilioClient:
    """In-memory Twilio stub recording outbound calls."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    async def start_call(
        self, to: str, from_: str, answer_url: str, status_callback_url: str
    ) -> str:
        self.calls.append(
            {
                "to": to,
                "from_": from_,
                "answer_url": answer_url,
                "status_callback_url": status_callback_url,
            }
        )
        return f"CA{len(self.calls):032d}"

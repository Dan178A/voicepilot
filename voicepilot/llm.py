"""LLM adapter: OpenAI-compatible chat completions client and a scripted fake."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from voicepilot.config import Settings

FAKE_DEFAULT_TEXT = "Is there anything else I can help you with?"


class LLMError(RuntimeError):
    """Raised when the LLM backend fails or returns an unusable response."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMReply:
    text: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLMClient(Protocol):
    async def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMReply: ...


def _parse_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


class OpenAICompatibleLLM:
    """Calls ``POST {base_url}/chat/completions`` on any OpenAI-compatible backend."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        http: httpx.AsyncClient,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.http = http
        self.timeout = timeout

    async def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMReply:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, *messages],
            "temperature": 0.3,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        url = f"{self.base_url.rstrip('/')}/chat/completions"
        try:
            response = await self.http.post(
                url,
                json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise LLMError(f"LLM request failed: {type(exc).__name__}") from exc

        if response.status_code >= 400:
            raise LLMError(f"LLM request failed with HTTP {response.status_code}")

        try:
            data = response.json()
        except ValueError as exc:
            raise LLMError("LLM returned invalid JSON") from exc

        try:
            message = data["choices"][0]["message"]
            if not isinstance(message, dict):
                raise TypeError("message is not an object")
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("LLM returned an unexpected response shape") from exc

        content = message.get("content")
        text = content if isinstance(content, str) else None

        raw_calls = message.get("tool_calls") or []
        if not isinstance(raw_calls, list):
            raise LLMError("LLM returned an unexpected response shape")
        tool_calls: list[ToolCall] = []
        for raw in raw_calls:
            try:
                function = raw["function"]
                call_id = str(raw.get("id") or "")
                name = str(function["name"])
                arguments = _parse_arguments(function.get("arguments"))
            except (AttributeError, KeyError, TypeError) as exc:
                raise LLMError("LLM returned an unexpected response shape") from exc
            tool_calls.append(ToolCall(id=call_id, name=name, arguments=arguments))

        return LLMReply(text=text, tool_calls=tool_calls)


class FakeLLM:
    """Deterministic LLM stub: returns scripted replies and records every call."""

    def __init__(self, replies: list[LLMReply] | None = None, delay: float = 0.0) -> None:
        self.replies: list[LLMReply] = list(replies or [])
        self.delay = delay
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMReply:
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        self.calls.append({"system": system, "messages": list(messages), "tools": list(tools)})
        if self.replies:
            return self.replies.pop(0)
        return LLMReply(text=FAKE_DEFAULT_TEXT, tool_calls=[])


def build_llm(settings: Settings, http: httpx.AsyncClient) -> LLMClient:
    """Return a FakeLLM unless a real API key is configured and fakes are disabled."""
    if settings.llm_use_fake or not settings.llm_api_key:
        return FakeLLM()
    return OpenAICompatibleLLM(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        model=settings.llm_model,
        http=http,
    )

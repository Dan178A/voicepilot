import json
import time as time_module
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from voicepilot.llm import (
    FakeLLM,
    LLMError,
    LLMReply,
    OpenAICompatibleLLM,
    ToolCall,
    build_llm,
)

SYSTEM = "You are Maya, an intake assistant."
MESSAGES: list[dict[str, Any]] = [{"role": "user", "content": "I need help for my mother"}]
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "qualify_lead",
            "description": "Store lead details",
            "parameters": {"type": "object", "properties": {"full_name": {"type": "string"}}},
        },
    }
]


def _make_llm(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    base_url: str = "https://llm.test/v1/",
    api_key: str = "sk-secret-test-key",
    model: str = "test-model",
    timeout: float = 30.0,
) -> tuple[OpenAICompatibleLLM, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = OpenAICompatibleLLM(
        base_url=base_url, api_key=api_key, model=model, http=http, timeout=timeout
    )
    return llm, http


async def test_openai_compatible_parses_tool_call_and_text():
    requests: list[httpx.Request] = []
    payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        payloads.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "c1",
                                        "type": "function",
                                        "function": {
                                            "name": "qualify_lead",
                                            "arguments": '{"full_name":"Ana"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": "Hi there"}}]})

    llm, http = _make_llm(handler)
    async with http:
        reply = await llm.complete(SYSTEM, MESSAGES, TOOLS)
        text_reply = await llm.complete(SYSTEM, MESSAGES, [])

    assert reply.text is None
    assert reply.tool_calls == [ToolCall("c1", "qualify_lead", {"full_name": "Ana"})]
    assert text_reply == LLMReply(text="Hi there", tool_calls=[])

    first = requests[0]
    assert first.method == "POST"
    assert str(first.url) == "https://llm.test/v1/chat/completions"
    assert first.headers["authorization"] == "Bearer sk-secret-test-key"
    assert payloads[0]["model"] == "test-model"
    assert payloads[0]["messages"] == [{"role": "system", "content": SYSTEM}, *MESSAGES]
    assert payloads[0]["temperature"] == 0.3
    assert payloads[0]["tools"] == TOOLS
    assert payloads[0]["tool_choice"] == "auto"
    assert "tools" not in payloads[1]
    assert "tool_choice" not in payloads[1]
    assert payloads[1]["messages"] == [{"role": "system", "content": SYSTEM}, *MESSAGES]


async def test_openai_compatible_parses_multiple_tool_calls_and_bad_arguments():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "Let me check.",
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "type": "function",
                                    "function": {
                                        "name": "qualify_lead",
                                        "arguments": '{"urgency":"high"}',
                                    },
                                },
                                {
                                    "id": "c2",
                                    "type": "function",
                                    "function": {"name": "lookup_caller", "arguments": "not-json"},
                                },
                                {
                                    "id": "c3",
                                    "type": "function",
                                    "function": {"name": "alert_team", "arguments": ""},
                                },
                            ],
                        }
                    }
                ]
            },
        )

    llm, http = _make_llm(handler)
    async with http:
        reply = await llm.complete(SYSTEM, MESSAGES, TOOLS)

    assert reply.text == "Let me check."
    assert reply.tool_calls == [
        ToolCall("c1", "qualify_lead", {"urgency": "high"}),
        ToolCall("c2", "lookup_caller", {}),
        ToolCall("c3", "alert_team", {}),
    ]


async def test_openai_compatible_raises_llm_error_on_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "internal error"}})

    llm, http = _make_llm(handler)
    async with http:
        with pytest.raises(LLMError) as excinfo:
            await llm.complete(SYSTEM, MESSAGES, TOOLS)

    assert "sk-secret-test-key" not in str(excinfo.value)
    assert "500" in str(excinfo.value)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, json={"error": "unauthorized"}),
        httpx.Response(200, text="this is not json"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"unexpected": True}),
        httpx.Response(200, json={"choices": [{"message": "nope"}]}),
        httpx.Response(
            200,
            json={"choices": [{"message": {"content": None, "tool_calls": "bad"}}]},
        ),
        httpx.Response(
            200,
            json={"choices": [{"message": {"content": None, "tool_calls": [{"id": "x"}]}}]},
        ),
    ],
    ids=[
        "http-401",
        "invalid-json",
        "empty-choices",
        "missing-choices",
        "message-not-object",
        "tool-calls-not-list",
        "tool-call-missing-function",
    ],
)
async def test_openai_compatible_raises_llm_error_on_bad_responses(response):
    llm, http = _make_llm(lambda request: response)
    async with http:
        with pytest.raises(LLMError):
            await llm.complete(SYSTEM, MESSAGES, TOOLS)


async def test_openai_compatible_wraps_transport_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    llm, http = _make_llm(handler)
    async with http:
        with pytest.raises(LLMError) as excinfo:
            await llm.complete(SYSTEM, MESSAGES, TOOLS)

    assert "sk-secret-test-key" not in str(excinfo.value)


async def test_fake_llm_pops_script_and_records_calls():
    first = LLMReply(text="first reply")
    second = LLMReply(text=None, tool_calls=[ToolCall("t1", "lookup_caller", {"phone": "+1"})])
    fake = FakeLLM([first, second])

    assert await fake.complete("sys-1", MESSAGES, TOOLS) is first
    assert await fake.complete("sys-2", [], []) is second
    default = await fake.complete("sys-3", [{"role": "user", "content": "hello"}], TOOLS)

    assert default == LLMReply(text="Is there anything else I can help you with?", tool_calls=[])
    assert len(fake.calls) == 3
    assert set(fake.calls[0]) == {"system", "messages", "tools"}
    assert fake.calls[0] == {"system": "sys-1", "messages": MESSAGES, "tools": TOOLS}
    assert fake.calls[1] == {"system": "sys-2", "messages": [], "tools": []}
    assert fake.calls[2]["system"] == "sys-3"
    assert fake.calls[2]["messages"] == [{"role": "user", "content": "hello"}]
    assert fake.calls[2]["tools"] == TOOLS


async def test_fake_llm_default_reply_without_script():
    fake = FakeLLM()
    reply = await fake.complete("sys", [], [])
    assert reply == LLMReply(text="Is there anything else I can help you with?", tool_calls=[])
    assert len(fake.calls) == 1


async def test_fake_llm_delay_sleeps_before_replying():
    fake = FakeLLM([LLMReply(text="slow")], delay=0.05)
    started = time_module.perf_counter()
    reply = await fake.complete("sys", [], [])
    elapsed = time_module.perf_counter() - started
    assert reply.text == "slow"
    assert elapsed >= 0.04
    assert len(fake.calls) == 1


async def test_build_llm_returns_fake_without_key(settings_factory):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as http:
        use_fake_with_key = settings_factory(llm_use_fake=True, llm_api_key="k")
        assert isinstance(build_llm(use_fake_with_key, http), FakeLLM)

        no_key = settings_factory(llm_use_fake=False, llm_api_key="")
        assert isinstance(build_llm(no_key, http), FakeLLM)

        real_settings = settings_factory(
            llm_use_fake=False,
            llm_api_key="k",
            llm_base_url="https://llm.test/v1/",
            llm_model="m1",
        )
        real = build_llm(real_settings, http)
        assert isinstance(real, OpenAICompatibleLLM)
        assert real.base_url == "https://llm.test/v1/"
        assert real.model == "m1"
        assert real.api_key == "k"
        assert real.http is http

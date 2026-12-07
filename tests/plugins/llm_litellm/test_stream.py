"""流式归一、错误映射与取消语义。"""

from __future__ import annotations

from typing import Any

import httpx
import litellm as litellm_module
import pytest
from portico_llm_litellm import Config, LiteLLMProvider

from portico.kernel.errors import UpstreamError, UpstreamTimeout
from portico.sdk import CanonicalRequest, ContentPart, Deployment, Item

DEPLOYMENT = Deployment(provider="openai", model="gpt-4o-mini")


def make_req(**kwargs: Any) -> CanonicalRequest:
    data: dict[str, Any] = {
        "id": "req_1",
        "trace_id": "trace_1",
        "model": "openai/gpt-4o-mini",
        "deployment": DEPLOYMENT,
        "items": [Item(type="message", role="user", content=[ContentPart(type="text", text="你好")])],
    }
    data.update(kwargs)
    return CanonicalRequest(**data)


class FakeStream:
    """假的 litellm 流对象：记录上游是否被关闭。"""

    def __init__(self, chunks: list[dict[str, Any]]) -> None:
        self.chunks = list(chunks)
        self.closed = False

    def __aiter__(self) -> FakeStream:
        return self

    async def __anext__(self) -> dict[str, Any]:
        if not self.chunks:
            raise StopAsyncIteration
        return self.chunks.pop(0)

    async def aclose(self) -> None:
        self.closed = True


def install_stream(
    monkeypatch: pytest.MonkeyPatch, chunks: list[dict[str, Any]]
) -> FakeStream:
    stream = FakeStream(chunks)

    async def fake_acompletion(**kwargs: Any) -> FakeStream:
        return stream

    monkeypatch.setattr(litellm_module, "acompletion", fake_acompletion)
    return stream


CHUNKS: list[dict[str, Any]] = [
    {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "你"}}]},
    {"choices": [{"index": 0, "delta": {"reasoning_content": "想"}}]},
    {"choices": [{"index": 0, "delta": {"content": "好"}}]},
    {
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "weather", "arguments": ""},
                        }
                    ]
                },
            }
        ]
    },
    {
        "choices": [
            {"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"city":'}}]}}
        ]
    },
    {
        "choices": [
            {"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"杭州"}'}}]}}
        ]
    },
    {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    {
        "choices": [],
        "usage": {
            "prompt_tokens": 11,
            "completion_tokens": 4,
            "prompt_tokens_details": {"cached_tokens": 3},
            "completion_tokens_details": {"reasoning_tokens": 2},
            "cache_creation_input_tokens": 1,
        },
    },
]


async def test_stream_normalizes_to_semantic_events(
    provider: LiteLLMProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_stream(monkeypatch, CHUNKS)
    events = [event async for event in provider.stream(make_req())]

    assert [event.type for event in events] == [
        "start",
        "text.delta",
        "reasoning.delta",
        "text.delta",
        "tool_call.delta",
        "tool_call.delta",
        "tool_call.delta",
        "tool_call.done",
        "usage",
        "end",
    ]
    assert events[0].provider == "openai"
    assert events[0].model == "openai/gpt-4o-mini"
    assert events[1].text == "你"
    assert events[1].index == 0
    assert events[2].text == "想"
    assert events[3].text == "好"

    deltas = [event for event in events if event.type == "tool_call.delta"]
    assert [event.text for event in deltas] == ["", '{"city":', '"杭州"}']
    assert deltas[0].call_id == "call_1"
    assert deltas[0].name == "weather"

    done = next(event for event in events if event.type == "tool_call.done")
    assert done.call_id == "call_1"
    assert done.name == "weather"
    assert done.arguments == {"city": "杭州"}

    usage = next(event for event in events if event.type == "usage")
    assert usage.usage is not None
    assert usage.usage.input_tokens == 11
    assert usage.usage.output_tokens == 4
    assert usage.usage.reasoning_tokens == 2
    assert usage.usage.cached_tokens == 3
    assert usage.usage.cache_write_tokens == 1
    assert usage.usage.source == "provider"

    end = events[-1]
    assert end.finish_reason == "tool_calls"
    assert events[1].raw is not None and "choices" in events[1].raw


async def test_stream_without_tool_calls(
    provider: LiteLLMProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_stream(
        monkeypatch,
        [
            {"choices": [{"index": 0, "delta": {"content": "你好"}, "finish_reason": "stop"}]},
        ],
    )
    events = [event async for event in provider.stream(make_req())]
    assert [event.type for event in events] == ["start", "text.delta", "end"]
    assert events[-1].finish_reason == "stop"


async def test_closing_generator_closes_upstream(
    provider: LiteLLMProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = install_stream(monkeypatch, CHUNKS)
    agen = provider.stream(make_req())
    first = await agen.__anext__()
    assert first.type == "start"
    await agen.aclose()
    assert stream.closed is True


async def test_timeout_maps_to_upstream_timeout(
    provider: LiteLLMProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_acompletion(**kwargs: Any) -> Any:
        raise litellm_module.Timeout(message="读超时", model="gpt-4o-mini", llm_provider="openai")

    monkeypatch.setattr(litellm_module, "acompletion", fake_acompletion)
    with pytest.raises(UpstreamTimeout) as excinfo:
        await provider.complete(make_req())
    assert excinfo.value.retryable is True


async def test_rate_limit_maps_to_retryable_upstream_error(
    provider: LiteLLMProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_acompletion(**kwargs: Any) -> Any:
        raise litellm_module.RateLimitError(message="限流", llm_provider="openai", model="gpt-4o-mini")

    monkeypatch.setattr(litellm_module, "acompletion", fake_acompletion)
    with pytest.raises(UpstreamError) as excinfo:
        await provider.complete(make_req())
    assert excinfo.value.retryable is True
    assert excinfo.value.status == 502


async def test_bad_request_maps_to_non_retryable_error(
    provider: LiteLLMProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_acompletion(**kwargs: Any) -> Any:
        raise litellm_module.BadRequestError(
            message="参数非法", model="gpt-4o-mini", llm_provider="openai"
        )

    monkeypatch.setattr(litellm_module, "acompletion", fake_acompletion)
    with pytest.raises(UpstreamError) as excinfo:
        await provider.complete(make_req())
    assert excinfo.value.retryable is False


async def test_connection_error_maps_to_retryable_error(
    provider: LiteLLMProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_acompletion(**kwargs: Any) -> Any:
        raise httpx.ConnectError("连不上")

    monkeypatch.setattr(litellm_module, "acompletion", fake_acompletion)
    with pytest.raises(UpstreamError) as excinfo:
        await provider.complete(make_req())
    assert excinfo.value.retryable is True


async def test_stream_errors_are_mapped_too(
    provider: LiteLLMProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_acompletion(**kwargs: Any) -> Any:
        raise litellm_module.Timeout(message="读超时", model="gpt-4o-mini", llm_provider="openai")

    monkeypatch.setattr(litellm_module, "acompletion", fake_acompletion)
    with pytest.raises(UpstreamTimeout):
        async for _ in provider.stream(make_req()):
            pass


async def test_api_key_never_leaks_into_error_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = LiteLLMProvider(Config(), {"openai": "sk-super-secret-value"})

    async def fake_acompletion(**kwargs: Any) -> Any:
        raise litellm_module.BadRequestError(
            message="key=sk-super-secret-value 非法", model="gpt-4o-mini", llm_provider="openai"
        )

    monkeypatch.setattr(litellm_module, "acompletion", fake_acompletion)
    with pytest.raises(UpstreamError) as excinfo:
        await adapter.complete(make_req())
    assert "sk-super-secret-value" not in excinfo.value.message
    assert "***" in excinfo.value.message


async def test_caps_from_litellm_model_info(provider: LiteLLMProvider) -> None:
    caps = await provider.caps("gpt-4o")
    assert caps.context_window == 128000
    assert caps.max_output_tokens == 16384
    assert caps.tools is True
    assert caps.vision is True
    assert caps.streaming is True
    assert caps.pricing and caps.pricing["input_per_token"] > 0


async def test_caps_fall_back_to_conservative_defaults(provider: LiteLLMProvider) -> None:
    caps = await provider.caps("definitely-not-a-real-model-xyz")
    assert caps.streaming is True
    assert caps.context_window is None
    assert caps.max_output_tokens is None
    assert caps.tools is False
    assert caps.vision is False
    assert caps.reasoning is False


async def test_caps_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = LiteLLMProvider(
        Config(caps_overrides={"openai/gpt-4o": {"vision": False, "context_window": 4096}}),
        {},
    )
    caps = await adapter.caps("openai/gpt-4o")
    assert caps.vision is False
    assert caps.context_window == 4096
    assert caps.tools is True  # 其余能力仍来自 litellm

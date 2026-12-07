"""真实 HTTP 端到端：本地假 OpenAI 兼容服务 + litellm 真调用。"""

from __future__ import annotations

from typing import Any

from portico_llm_litellm import Config, LiteLLMProvider

from portico.sdk import (
    CanonicalRequest,
    ContentPart,
    Deployment,
    Item,
    SamplingParams,
    ToolDef,
)


def make_req(base_url: str, **kwargs: Any) -> CanonicalRequest:
    data: dict[str, Any] = {
        "id": "req_http",
        "trace_id": "trace_http",
        "model": "openai/gpt-4o-mini",
        "deployment": Deployment(provider="openai", model="gpt-4o-mini", base_url=base_url),
        "items": [Item(type="message", role="user", content=[ContentPart(type="text", text="你好")])],
        "params": SamplingParams(temperature=0.2, max_output_tokens=64),
    }
    data.update(kwargs)
    return CanonicalRequest(**data)


async def test_http_non_streaming(fake_openai: Any) -> None:
    provider = LiteLLMProvider(Config(), {"openai": "sk-test-key"})
    response = await provider.complete(make_req(fake_openai.base_url))

    assert response.items[0].text() == "你好"
    assert response.finish_reason == "stop"
    assert response.usage.input_tokens == 11
    assert response.usage.output_tokens == 2
    assert response.usage.source == "provider"

    sent = fake_openai.state["requests"][-1]
    assert sent["messages"] == [{"role": "user", "content": "你好"}]
    assert sent["temperature"] == 0.2
    assert sent["max_tokens"] == 64
    assert sent["model"] == "gpt-4o-mini"
    assert not sent.get("stream")


async def test_http_streaming(fake_openai: Any) -> None:
    provider = LiteLLMProvider(Config(), {"openai": "sk-test-key"})
    events = [event async for event in provider.stream(make_req(fake_openai.base_url))]

    assert [event.type for event in events] == [
        "start",
        "text.delta",
        "text.delta",
        "usage",
        "end",
    ]
    assert "".join(event.text or "" for event in events if event.type == "text.delta") == "你好"
    usage = next(event for event in events if event.type == "usage")
    assert usage.usage is not None
    assert usage.usage.input_tokens == 11
    assert usage.usage.cached_tokens == 3
    assert events[-1].finish_reason == "stop"

    sent = fake_openai.state["requests"][-1]
    assert sent["stream"] is True
    assert sent["stream_options"] == {"include_usage": True}


async def test_http_streaming_with_tools(fake_openai: Any) -> None:
    provider = LiteLLMProvider(Config(), {"openai": "sk-test-key"})
    req = make_req(
        fake_openai.base_url,
        tools=[
            ToolDef(
                name="weather",
                description="查天气",
                parameters={"type": "object", "properties": {"city": {"type": "string"}}},
                requires_approval=True,
            )
        ],
    )
    events = [event async for event in provider.stream(req)]
    assert events[0].type == "start"

    sent = fake_openai.state["requests"][-1]
    assert sent["tools"][0]["function"]["name"] == "weather"
    assert "requires_approval" not in str(sent["tools"])

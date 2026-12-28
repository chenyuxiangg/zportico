"""规范 → litellm 的翻译规则。"""

from __future__ import annotations

from typing import Any

import litellm as litellm_module
import pytest
from portico_llm_litellm import Config, LiteLLMProvider

from portico.sdk import (
    CanonicalRequest,
    ContentPart,
    Deployment,
    Item,
    SamplingParams,
    SystemBlock,
    ToolDef,
)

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


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """替换 litellm.acompletion，捕获调用参数。"""
    calls: list[dict[str, Any]] = []

    async def fake_acompletion(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }

    monkeypatch.setattr(litellm_module, "acompletion", fake_acompletion)
    return calls


def test_items_become_messages(provider: LiteLLMProvider) -> None:
    req = make_req(
        items=[
            Item(type="message", role="user", content=[ContentPart(type="text", text="第一句")]),
            Item(
                type="message",
                role="assistant",
                content=[ContentPart(type="text", text="回复")],
            ),
        ]
    )
    assert provider.build_messages(req) == [
        {"role": "user", "content": "第一句"},
        {"role": "assistant", "content": "回复"},
    ]


def test_system_blocks_and_system_message_merge(provider: LiteLLMProvider) -> None:
    req = make_req(
        system_blocks=[
            SystemBlock(name="memory", text="记忆块", order=20),
            SystemBlock(name="kb", text="知识块", order=10),
        ],
        items=[
            Item(type="message", role="system", content=[ContentPart(type="text", text="人设")]),
            Item(type="message", role="user", content=[ContentPart(type="text", text="你好")]),
        ],
    )
    messages = provider.build_messages(req)
    assert messages[0] == {"role": "system", "content": "知识块\n\n记忆块\n\n人设"}
    assert messages[1]["role"] == "user"


def test_multimodal_parts_become_openai_style(provider: LiteLLMProvider) -> None:
    req = make_req(
        items=[
            Item(
                type="message",
                role="user",
                content=[
                    ContentPart(type="text", text="看图"),
                    ContentPart(type="image", url="https://example.com/a.png"),
                    ContentPart(type="audio", data="AAAA", mime_type="audio/wav"),
                    ContentPart(type="file", data="Zm9v", vendor={"filename": "a.txt"}),
                ],
            )
        ]
    )
    content = provider.build_messages(req)[0]["content"]
    assert content[0] == {"type": "text", "text": "看图"}
    assert content[1] == {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}
    assert content[2] == {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}}
    assert content[3] == {"type": "file", "file": {"file_data": "Zm9v", "filename": "a.txt"}}


def test_function_call_and_output(provider: LiteLLMProvider) -> None:
    req = make_req(
        items=[
            Item(type="message", role="user", content=[ContentPart(type="text", text="查天气")]),
            Item(type="function_call", call_id="call_1", name="weather", arguments={"city": "杭州"}),
            Item(type="function_call_output", call_id="call_1", content=[ContentPart(type="text", text="晴")]),
        ]
    )
    messages = provider.build_messages(req)
    assert messages[1]["role"] == "assistant"
    assert messages[1]["tool_calls"] == [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "weather", "arguments": '{"city": "杭州"}'},
        }
    ]
    assert messages[2] == {"role": "tool", "tool_call_id": "call_1", "content": "晴"}


def test_reasoning_dropped_by_default(provider: LiteLLMProvider) -> None:
    req = make_req(
        items=[
            Item(type="reasoning", content=[ContentPart(type="text", text="想了一下")]),
            Item(type="message", role="user", content=[ContentPart(type="text", text="你好")]),
        ]
    )
    assert provider.build_messages(req) == [{"role": "user", "content": "你好"}]


def test_reasoning_kept_when_requested_and_supported(provider: LiteLLMProvider) -> None:
    req = make_req(
        deployment=Deployment(provider="openai", model="o1"),
        metadata={"keep_reasoning": True},
        items=[
            Item(type="reasoning", content=[ContentPart(type="text", text="想了一下")]),
            Item(type="message", role="user", content=[ContentPart(type="text", text="你好")]),
        ],
    )
    messages = provider.build_messages(req)
    assert messages[0] == {"role": "assistant", "content": None, "reasoning_content": "想了一下"}


def test_tools_become_openai_functions(provider: LiteLLMProvider) -> None:
    req = make_req(
        tools=[
            ToolDef(
                name="weather",
                description="查天气",
                parameters={"type": "object", "properties": {"city": {"type": "string"}}},
                requires_approval=True,
            )
        ]
    )
    kwargs = provider.build_kwargs(req, stream=False)
    assert kwargs["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "weather",
                "description": "查天气",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
            },
        }
    ]
    assert "requires_approval" not in str(kwargs["tools"])


def test_params_map_to_litellm(provider: LiteLLMProvider) -> None:
    req = make_req(
        params=SamplingParams(
            temperature=0.3,
            top_p=0.9,
            max_output_tokens=256,
            stop=["\n\n"],
            response_format={"type": "json_object"},
            reasoning_effort="high",
        )
    )
    kwargs = provider.build_kwargs(req, stream=False)
    assert kwargs["temperature"] == 0.3
    assert kwargs["top_p"] == 0.9
    assert kwargs["max_tokens"] == 256
    assert kwargs["stop"] == ["\n\n"]
    assert kwargs["response_format"] == {"type": "json_object"}
    # 档位走 extra_body，不走顶层参数：LiteLLM 按厂商白名单过滤顶层参数，
    # 顶层发出去有的厂商收不到（等于用户以为在高强度档位上跑，其实没生效）。
    assert "reasoning_effort" not in kwargs
    assert kwargs["extra_body"]["reasoning_effort"] == "high"


def test_vendor_fields_go_to_extra_body(provider: LiteLLMProvider) -> None:
    req = make_req(
        params=SamplingParams(vendor={"enable_thinking": True}),
        metadata={"vendor": {"top_k": 5}},
    )
    kwargs = provider.build_kwargs(req, stream=False)
    assert kwargs["extra_body"] == {"top_k": 5, "enable_thinking": True}


def test_deployment_and_api_key(provider: LiteLLMProvider) -> None:
    req = make_req(
        deployment=Deployment(provider="openai", model="gpt-4o-mini", base_url="http://127.0.0.1:9/v1")
    )
    kwargs = provider.build_kwargs(req, stream=False)
    assert kwargs["model"] == "openai/gpt-4o-mini"
    assert kwargs["api_base"] == "http://127.0.0.1:9/v1"
    assert kwargs["api_key"] == "sk-test-key"
    assert kwargs["timeout"] == 10.0
    assert kwargs["drop_params"] is True


def test_stream_kwargs_request_usage(provider: LiteLLMProvider) -> None:
    kwargs = provider.build_kwargs(make_req(), stream=True)
    assert kwargs["stream"] is True
    assert kwargs["stream_options"] == {"include_usage": True}


def test_minimax_stream_requests_usage(provider: LiteLLMProvider) -> None:
    """MiniMax 不带 stream_options 时流末帧 usage 为 null，计量只能估算。"""
    req = make_req(deployment=Deployment(provider="minimax", model="MiniMax-M4"))
    kwargs = provider.build_kwargs(req, stream=True)
    assert kwargs["model"] == "minimax/MiniMax-M4"
    assert kwargs["stream_options"] == {"include_usage": True}


def test_provider_alias_maps_to_litellm_prefix() -> None:
    adapter = LiteLLMProvider(Config(), {})
    req = make_req(deployment=Deployment(provider="zhipuai", model="glm-4"))
    assert adapter.build_kwargs(req, stream=False)["model"] == "zai/glm-4"


async def test_complete_passes_kwargs_to_litellm(
    provider: LiteLLMProvider, captured: list[dict[str, Any]]
) -> None:
    response = await provider.complete(make_req())
    assert len(captured) == 1
    assert captured[0]["model"] == "openai/gpt-4o-mini"
    assert captured[0]["messages"] == [{"role": "user", "content": "你好"}]
    assert response.items[0].text() == "ok"
    assert response.usage.input_tokens == 1


def test_internal_portico_vendor_keys_do_not_reach_the_provider():
    """`portico.*` 是网关记账标记（压缩 checkpoint、预算账单），不能出站。"""
    provider = LiteLLMProvider(Config(), {"openai": "sk-test-key"})
    req = make_req(
        items=[
            Item(
                type="message",
                role="user",
                content=[ContentPart(type="text", text="摘要…")],
                vendor={"portico.kind": "compaction_checkpoint"},
            )
        ]
    )
    messages = provider.build_messages(req)
    assert messages, "至少要有一条 message"
    assert all(not key.startswith("portico.") for message in messages for key in message)
    # 其他 vendor 键照旧透传（厂商私有字段走这里）
    passthrough = Item(
        type="message",
        role="user",
        content=[ContentPart(type="text", text="hi")],
        vendor={"cache_control": {"type": "ephemeral"}},
    )
    assert provider.build_messages(make_req(items=[passthrough]))[-1]["cache_control"] == {
        "type": "ephemeral"
    }

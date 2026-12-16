"""思考档位怎么发到线上。

判据只有一条：**档位必须走 extra_body**。

LiteLLM 按厂商白名单过滤顶层参数：zai（GLM-5.4/4.5）、volcengine、
minimax/DeepSeek-Flash 的顶层 `reasoning_effort` 会被它丢掉或直接报错；
DeepSeek 官方文档也写明 `thinking` 必须放在 `extra_body` 里。走顶层就等于
「用户以为在高强度档位上跑，厂商那边其实收不到」——线上回显探针已经证过。
"""

from __future__ import annotations

from typing import Any

import pytest
from portico_llm_litellm import Config, LiteLLMProvider

from portico.sdk import (
    CanonicalRequest,
    ContentPart,
    Deployment,
    Item,
    SamplingParams,
)


def make_req(deployment: Deployment, **kwargs: Any) -> CanonicalRequest:
    data: dict[str, Any] = {
        "id": "req_1",
        "trace_id": "trace_1",
        "model": deployment.key,
        "deployment": deployment,
        "items": [Item(type="message", role="user", content=[ContentPart(type="text", text="你好")])],
    }
    data.update(kwargs)
    return CanonicalRequest(**data)


@pytest.fixture
def provider() -> LiteLLMProvider:
    return LiteLLMProvider(Config(api_keys={}))


def test_effort_goes_into_extra_body(provider: LiteLLMProvider) -> None:
    """档位进 extra_body，不进顶层参数。"""
    deployment = Deployment(provider="minimax", model="MiniMax-M4")
    req = make_req(deployment, params=SamplingParams(reasoning_effort="high"))

    kwargs = provider.build_kwargs(req, stream=False)

    assert "reasoning_effort" not in kwargs
    assert kwargs["extra_body"] == {"reasoning_effort": "high"}


def test_off_becomes_thinking_disabled(provider: LiteLLMProvider) -> None:
    """「关闭思考」翻译成 thinking.type=disabled。"""
    deployment = Deployment(provider="deepseek", model="deepseek-flash")
    req = make_req(deployment, params=SamplingParams(reasoning_effort="off"))

    kwargs = provider.build_kwargs(req, stream=False)

    assert kwargs["extra_body"] == {"thinking": {"type": "disabled"}}


def test_effort_wins_over_handwritten_vendor_params(provider: LiteLLMProvider) -> None:
    """档位是界面上的专用控件：不能被请求里手写的 vendor 参数悄悄盖掉。"""
    deployment = Deployment(provider="zhipu", model="glm-5.4")
    req = make_req(
        deployment,
        params=SamplingParams(reasoning_effort="high", vendor={"reasoning_effort": "low"}),
    )

    kwargs = provider.build_kwargs(req, stream=False)

    assert kwargs["extra_body"]["reasoning_effort"] == "high"


def test_no_effort_means_no_extra_body(provider: LiteLLMProvider) -> None:
    """没选档位就不带参数，让厂商用自己的默认档。"""
    deployment = Deployment(provider="minimax", model="MiniMax-M4")
    req = make_req(deployment, params=SamplingParams())

    kwargs = provider.build_kwargs(req, stream=False)

    assert "extra_body" not in kwargs
    assert "reasoning_effort" not in kwargs

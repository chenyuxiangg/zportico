"""契约测试：llm.litellm 的请求级凭证。

请求自己带的凭证优先于全局厂商表；密钥进了错误信息要脱敏（错误会落到事件流与响应体）。
"""

from __future__ import annotations

from typing import Any

import pytest
from portico_llm_litellm import Config, LiteLLMProvider
from pydantic import SecretStr

from portico.kernel.errors import UpstreamError
from portico.kernel.types import CanonicalRequest, ContentPart, Deployment, Item, SamplingParams

REQUEST_SECRET = "sk-request-level-123456"
GLOBAL_SECRET = "sk-global-key-654321"


def make_req(**kwargs: Any) -> CanonicalRequest:
    data: dict[str, Any] = {
        "id": "req_1",
        "trace_id": "trace_1",
        "model": "smart",
        "items": [Item(type="message", role="user", content=[ContentPart(type="text", text="你好")])],
    }
    data.update(kwargs)
    return CanonicalRequest(**data)


@pytest.fixture
def adapter() -> LiteLLMProvider:
    return LiteLLMProvider(Config(timeout_s=10.0), {"zhipu": GLOBAL_SECRET})


def test_request_key_wins_over_vendor_table(adapter: LiteLLMProvider) -> None:
    req = make_req(
        deployment=Deployment(provider="zhipu", model="glm-4.7"),
        credentials={"zhipu": SecretStr(REQUEST_SECRET)},
    )
    assert adapter.build_kwargs(req, stream=False)["api_key"] == REQUEST_SECRET


def test_request_key_used_when_vendor_has_none() -> None:
    adapter = LiteLLMProvider(Config(), {})
    req = make_req(
        deployment=Deployment(provider="zhipu", model="glm-4.7"),
        credentials={"zhipu": SecretStr(REQUEST_SECRET)},
    )
    assert adapter.build_kwargs(req, stream=False)["api_key"] == REQUEST_SECRET


def test_vendor_table_still_used_without_request_key(adapter: LiteLLMProvider) -> None:
    req = make_req(deployment=Deployment(provider="zhipu", model="glm-4.7"))
    assert adapter.build_kwargs(req, stream=False)["api_key"] == GLOBAL_SECRET


def test_request_key_for_other_vendor_is_ignored(adapter: LiteLLMProvider) -> None:
    """凭证按厂商名匹配：给别的厂商带的钥匙不会串到这一轮。"""
    req = make_req(
        deployment=Deployment(provider="zhipu", model="glm-4.7"),
        credentials={"deepseek": SecretStr(REQUEST_SECRET)},
    )
    assert adapter.build_kwargs(req, stream=False)["api_key"] == GLOBAL_SECRET


def test_error_message_redacts_request_level_key(adapter: LiteLLMProvider) -> None:
    req = make_req(credentials={"zhipu": SecretStr(REQUEST_SECRET)})
    exc = RuntimeError(f"upstream rejected key {REQUEST_SECRET}")

    mapped = adapter._error(exc, req)

    assert isinstance(mapped, UpstreamError)
    assert REQUEST_SECRET not in mapped.message
    assert "***" in mapped.message


def test_error_message_redacts_global_key_without_request(adapter: LiteLLMProvider) -> None:
    mapped = adapter._error(RuntimeError(f"bad key {GLOBAL_SECRET}"))
    assert GLOBAL_SECRET not in mapped.message


# ---------- 请求级超时与透传字段 ----------


def test_request_timeout_overrides_plugin_config(adapter: LiteLLMProvider) -> None:
    req = make_req(timeout_s=3.5)
    assert adapter.build_kwargs(req, stream=False)["timeout"] == 3.5


def test_plugin_timeout_used_without_request_timeout(adapter: LiteLLMProvider) -> None:
    assert adapter.build_kwargs(make_req(), stream=False)["timeout"] == 10.0


def test_request_vendor_merges_into_extra_body(adapter: LiteLLMProvider) -> None:
    req = make_req(
        params=SamplingParams(vendor={"top_k": 5}),
        metadata={"vendor": {"enable_search": True}},
        request_vendor={"enable_thinking": True},
    )
    assert adapter.build_kwargs(req, stream=False)["extra_body"] == {
        "enable_search": True,
        "top_k": 5,
        "enable_thinking": True,
    }

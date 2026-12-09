"""契约测试：请求级配置与凭证（内核侧）。

三条底线：

1. 请求级部署覆盖优先于注册表（别名、默认路由都不参与）；
2. 凭证值只给适配器看，序列化、留痕、repr 一律是星号；
3. 路由之后凭证还在（`for_deployment` 不能把它弄丢）。
"""

from __future__ import annotations

import pytest
from helpers import collect, make_rc, make_request
from pydantic import SecretStr

from portico.kernel.pipeline import summarize_request
from portico.kernel.types import Deployment

SECRET = "sk-request-level-secret"


def _override() -> Deployment:
    return Deployment(provider="zhipu", model="glm-4.7", base_url="https://open.bigmodel.cn/api/paas/v4")


# ---------- 部署覆盖 ----------


async def test_override_bypasses_registry(harness, monkeypatch) -> None:
    """给了请求级部署就不查注册表：别名怎么配都拦不住这一轮。"""
    calls: list[str] = []
    original = harness.kernel.registry.resolve

    def spy(model):  # type: ignore[no-untyped-def]
        calls.append(model)
        return original(model)

    monkeypatch.setattr(harness.kernel.registry, "resolve", spy)

    req = make_request(model="smart", deployment_override=_override())
    events = await collect(harness.kernel.pipeline.stream(req, make_rc()))

    assert [ev.type for ev in events][-1] == "end"
    assert calls == []
    bound = harness.fake_llm.requests[-1]
    assert bound.deployment is not None
    assert bound.deployment.model == "glm-4.7"
    assert bound.deployment.provider == "zhipu"


async def test_without_override_registry_still_decides(harness) -> None:
    """不带 overrides 的请求行为不变：仍然走注册表别名。"""
    req = make_request(model="smart")
    await collect(harness.kernel.pipeline.stream(req, make_rc()))

    bound = harness.fake_llm.requests[-1]
    assert bound.deployment is not None
    assert bound.deployment.model == "fake-model"


async def test_override_does_not_touch_registry_state(harness) -> None:
    """请求级配置只在这一轮有效：不写回注册表，下一轮照旧。"""
    await collect(
        harness.kernel.pipeline.stream(
            make_request(model="smart", deployment_override=_override()), make_rc()
        )
    )
    await collect(harness.kernel.pipeline.stream(make_request(model="smart"), make_rc()))

    assert harness.fake_llm.requests[-1].deployment.model == "fake-model"
    assert [d.model for d in harness.kernel.registry.deployments("smart")] == [
        "fake-model",
        "fake-model-2",
    ]


# ---------- 凭证不外泄 ----------


def test_request_dump_masks_credentials() -> None:
    req = make_request(credentials={"zhipu": SecretStr(SECRET)})

    assert SECRET not in str(req.model_dump(mode="json"))
    assert SECRET not in str(req.model_dump())
    assert SECRET not in repr(req)
    assert SECRET not in str(req.credentials["zhipu"])
    # 只有显式取值的调用方（适配器）拿得到明文
    assert req.credentials["zhipu"].get_secret_value() == SECRET


def test_summarize_request_records_providers_not_values() -> None:
    """留痕要能看出「这一轮用了请求级凭证」，但不能带出值。"""
    req = make_request(deployment_override=_override(), credentials={"zhipu": SecretStr(SECRET)})
    summary = summarize_request(req, requested_model="smart")

    assert summary["credential_providers"] == ["zhipu"]
    assert summary["deployment_override"]["model"] == "glm-4.7"
    assert SECRET not in str(summary)


def test_credentials_survive_routing() -> None:
    req = make_request(credentials={"zhipu": SecretStr(SECRET)})
    bound = req.for_deployment(_override())

    assert bound.credentials["zhipu"].get_secret_value() == SECRET


async def test_bound_event_carries_no_secret(harness) -> None:
    """事件流里落下来的 `request.bound` 只有厂商名。"""
    seen: list[dict] = []

    async def on_event(name: str, payload: dict) -> None:
        seen.append(payload)

    harness.kernel.events.subscribe("request.bound", on_event)

    req = make_request(credentials={"zhipu": SecretStr(SECRET)})
    await collect(harness.kernel.pipeline.stream(req, make_rc()))

    assert seen, "request.bound 没有发出"
    assert SECRET not in str(seen)
    assert seen[0]["request"]["credential_providers"] == ["zhipu"]


# ---------- 凭证随请求走完整条链路 ----------


async def test_provider_receives_request_level_credentials(harness) -> None:
    req = make_request(credentials={"zhipu": SecretStr(SECRET)})
    await collect(harness.kernel.pipeline.stream(req, make_rc()))

    bound = harness.fake_llm.requests[-1]
    assert bound.credentials["zhipu"].get_secret_value() == SECRET


@pytest.mark.parametrize("field", ["credentials", "deployment_override"])
def test_new_fields_default_to_empty(field: str) -> None:
    """不加字段时行为不变：默认没有凭证、没有覆盖。"""
    req = make_request()
    value = getattr(req, field)
    assert value in ({}, None)


# ---------- 请求级超时与透传字段 ----------


def test_summarize_request_records_timeout_and_vendor() -> None:
    req = make_request(timeout_s=7.5, request_vendor={"enable_thinking": True})
    summary = summarize_request(req)

    assert summary["timeout_s"] == 7.5
    assert summary["request_vendor"] == {"enable_thinking": True}


async def test_timeout_and_vendor_reach_the_provider(harness) -> None:
    req = make_request(timeout_s=7.5, request_vendor={"enable_thinking": True})
    await collect(harness.kernel.pipeline.stream(req, make_rc()))

    bound = harness.fake_llm.requests[-1]
    assert bound.timeout_s == 7.5
    assert bound.request_vendor == {"enable_thinking": True}

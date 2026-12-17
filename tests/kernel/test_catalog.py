"""模型目录的用例：动态发现、功能分类与免费标记。"""
from __future__ import annotations

import httpx
import pytest

from portico.kernel.catalog import (
    CATEGORY_AUDIO,
    CATEGORY_EMBEDDING,
    CATEGORY_IMAGE,
    CATEGORY_MULTIMODAL,
    CATEGORY_TEXT,
    CATEGORY_VIDEO,
    ModelCatalog,
)
from portico.kernel.config import VendorConfig


def _vendor(provider: str = "zhipu", **kwargs) -> VendorConfig:
    data = {
        "provider": provider,
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "key": "${secret:TEST_KEY}",
    }
    data.update(kwargs)
    return VendorConfig(**data)


def _client(payload: dict, status: int = 200) -> httpx.AsyncClient:
    """一个只回固定内容的假 HTTP 客户端。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload, request=request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_discovers_models_from_vendor_api() -> None:
    catalog = ModelCatalog()
    client = _client({"data": [{"id": "glm-4.7"}, {"id": "glm-5.3"}]})
    vendors = await catalog.discover([_vendor()], keys={"zhipu": "sk-test"}, client=client)
    await client.aclose()

    assert len(vendors) == 1
    assert vendors[0].available is True
    ids = [m.model_id for m in vendors[0].models]
    assert "glm-4.7" in ids
    assert "glm-5.3" in ids


async def test_vendor_without_key_is_marked_unavailable() -> None:
    catalog = ModelCatalog()
    client = _client({"data": [{"id": "glm-4.7"}]})
    vendors = await catalog.discover([_vendor()], keys={}, client=client)
    await client.aclose()

    assert vendors[0].available is False
    assert vendors[0].error == "未配置密钥"


async def test_vendor_api_failure_does_not_break_the_catalog() -> None:
    catalog = ModelCatalog()
    client = _client({"error": "boom"}, status=500)
    vendors = await catalog.discover([_vendor()], keys={"zhipu": "sk-test"}, client=client)
    await client.aclose()

    assert vendors[0].available is False
    assert "500" in (vendors[0].error or "")


async def test_extra_models_are_included() -> None:
    """厂商接口不列、但仍然能调的存量型号，靠 extra_models 补进来。"""
    catalog = ModelCatalog()
    client = _client({"data": [{"id": "glm-4.7"}]})
    vendors = await catalog.discover(
        [_vendor(extra_models=["glm-4v", "glm-4.6v"])],
        keys={"zhipu": "sk-test"},
        client=client,
    )
    await client.aclose()

    ids = {m.model_id: m for m in vendors[0].models}
    assert "glm-4v" in ids
    assert ids["glm-4v"].sources == ["extra"]


def test_classifies_by_capability() -> None:
    """LiteLLM 的 mode 与能力决定分类；表里没有就按名字猜。"""
    from portico.kernel.catalog import _classify

    assert _classify({"mode": "chat"}, "x")[0] == CATEGORY_TEXT
    assert _classify({"mode": "chat", "supports_vision": True}, "x")[0] == CATEGORY_MULTIMODAL
    assert _classify({"mode": "embedding"}, "x")[0] == CATEGORY_EMBEDDING
    assert _classify({"mode": "image_generation"}, "x")[0] == CATEGORY_IMAGE
    assert _classify({"mode": "video_generation"}, "x")[0] == CATEGORY_VIDEO
    assert _classify({"mode": "audio_speech"}, "x")[0] == CATEGORY_AUDIO
    # 表里没有：靠名字猜
    assert _classify({}, "glm-4v")[0] == CATEGORY_MULTIMODAL
    assert _classify({}, "glm-5v-turbo")[0] == CATEGORY_MULTIMODAL
    assert _classify({}, "text-embedding-3-small")[0] == CATEGORY_EMBEDDING
    assert _classify({}, "deepseek-v3")[0] == CATEGORY_TEXT


def test_free_flag_comes_from_pricing() -> None:
    """输入输出单价都是 0 才是免费；表里查不到就标未知。"""
    from portico.kernel.catalog import _is_free

    assert _is_free({"input_cost_per_token": 0, "output_cost_per_token": 0}) is True
    assert _is_free({"input_cost_per_token": 1e-06, "output_cost_per_token": 2e-06}) is False
    assert _is_free({}) is None


def test_static_lookup_uses_litellm_alias() -> None:
    """配置里的 zhipuai 对应 LiteLLM 的 zai，两边都要能查到。"""
    from portico.kernel.catalog import _static_info

    model_map = {"zai/glm-4.7-flash": {"input_cost_per_token": 0, "output_cost_per_token": 0}}
    assert _static_info(model_map, "zhipu", "glm-4.7-flash")
    assert _static_info(model_map, "zhipuai", "glm-4.7-flash")
    assert _static_info(model_map, "openai", "glm-4.7-flash") == {}


@pytest.mark.parametrize("provider", ["zhipu", "zhipuai"])
async def test_static_models_join_the_catalog(provider: str) -> None:
    """LiteLLM 表里属于该厂商的型号也要进目录：厂商接口常不列全。"""
    catalog = ModelCatalog()
    catalog._model_map = {  # noqa: SLF001 - 直接注入静态表，避免依赖 litellm 的版本内容
        "zai/glm-4.7-flash": {"mode": "chat", "input_cost_per_token": 0, "output_cost_per_token": 0},
        "zai/glm-5.3": {"mode": "chat", "input_cost_per_token": 1e-06, "output_cost_per_token": 2e-06},
        "openai/gpt-4o": {"mode": "chat"},
    }
    client = _client({"data": []})
    vendors = await catalog.discover(
        [_vendor(provider=provider)], keys={provider: "sk-test"}, client=client
    )
    await client.aclose()

    ids = {m.model_id: m for m in vendors[0].models}
    assert "glm-4.7-flash" in ids
    assert ids["glm-4.7-flash"].free is True
    assert ids["glm-5.3"].free is False
    assert "gpt-4o" not in ids


def test_normalize_model_id_strips_snapshot_suffix() -> None:
    """快照后缀是版本号，不是型号名的一部分。"""
    from portico.kernel.catalog import normalize_model_id

    assert normalize_model_id("deepseek-v4-1-flash-261017") == "deepseek-v4-1-flash"
    assert normalize_model_id("claude-3-5-sonnet-20241022") == "claude-3-5-sonnet"
    assert normalize_model_id("gpt-4-0613") == "gpt-4"
    # 带字母的型号名不能被截断
    assert normalize_model_id("qwen-2.5-32b") == "qwen-2.5-32b"
    assert normalize_model_id("glm-4.7-flash") == "glm-4.7-flash"


def test_static_lookup_falls_back_to_normalized_snapshot() -> None:
    """厂商列表给的是带日期后缀的快照，LiteLLM 表里只有不带后缀的名字。"""
    from portico.kernel.catalog import _static_info

    model_map = {"deepseek/deepseek-v4-1-flash": {"max_input_tokens": 1048576}}
    info = _static_info(model_map, "deepseek", "deepseek-v4-1-flash-261017")
    assert info["max_input_tokens"] == 1048576


async def test_catalog_model_carries_capability_data() -> None:
    """目录里的型号要带上窗口与思考档位（界面档位选择器的数据源）。"""
    catalog = ModelCatalog()
    client = _client({"data": [{"id": "glm-5.4"}, {"id": "glm-4"}, {"id": "glm-5.3-flash"}]})
    vendors = await catalog.discover([_vendor()], keys={"zhipu": "sk-test"}, client=client)
    await client.aclose()

    models = {m.model_id: m for m in vendors[0].models}
    glm54 = models["glm-5.4"]
    assert glm54.context_window == 1_000_000
    assert glm54.max_output_tokens == 131_072
    assert glm54.reasoning_efforts == ["max", "high", "low"]
    assert glm54.default_reasoning_effort == "max"
    assert glm54.thinking == "always"
    assert glm54.capability_source == "vendor"
    # flash 类长窗口模型带保守的压缩压力窗口。
    glm53_flash = models["glm-5.3-flash"]
    assert glm53_flash.context_window == 1_000_000
    assert glm53_flash.compaction_window == 131_072
    # 不支持思考的型号：档位为空，界面不给选项。
    glm4 = models["glm-4"]
    assert glm4.reasoning_efforts == []
    assert glm4.thinking == "off"


async def test_catalog_to_dict_exposes_effort_fields() -> None:
    """目录接口的 JSON 里要能看到档位。"""
    catalog = ModelCatalog()
    client = _client({"data": [{"id": "MiniMax-M4"}]})
    vendors = await catalog.discover(
        [_vendor(provider="minimax")], keys={"minimax": "sk-test"}, client=client
    )
    await client.aclose()

    payload = vendors[0].to_dict()
    model = payload["models"][0]
    assert model["reasoning_efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert model["default_reasoning_effort"] == "max"
    assert model["thinking"] == "always"
    assert model["compaction_window"] is None

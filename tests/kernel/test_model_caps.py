"""型号能力表：窗口、输出上限、思考档位、思考开关。

判据对准三件事：
1. 表里的数字与厂商文档一致（每条都注明出处，见 docs/model-capabilities.md）；
2. 档位规则是「不支持就报错」，不是「悄悄发过去让厂商忽略」；
3. 配置（models.yaml 的 model_caps）压过内置表。
"""

from __future__ import annotations

import pytest

from portico.kernel.model_caps import (
    EFFORT_OFF,
    THINKING_ALWAYS,
    THINKING_OFF,
    THINKING_OPTIONAL,
    ModelCapability,
    capability_from_caps,
    effort_error,
    lookup_capability,
    merge_capabilities,
    normalize_provider,
    parse_override,
    vendor_payload,
)
from portico.kernel.types import ModelCaps


def test_minimax_m4_carries_vendor_specs() -> None:
    """M4：1M 上下文、输出上限 256K、五档思考、强制思考不可关。"""
    cap = lookup_capability("minimax", "MiniMax-M4")
    assert cap is not None
    assert cap.context_window == 1_000_000
    assert cap.max_output_tokens == 262_144
    assert cap.reasoning_efforts == ("low", "medium", "high", "xhigh", "max")
    assert cap.default_reasoning_effort == "max"
    assert cap.thinking == THINKING_ALWAYS
    assert cap.can_disable_thinking is False


def test_lookup_strips_snapshot_suffix() -> None:
    """方舟的快照名（-261017）要能查到同一个型号。"""
    cap = lookup_capability("volcengine", "deepseek-v4-1-flash-261017")
    assert cap is not None
    assert cap.context_window == 1_048_576
    assert cap.compaction_window == 131_072
    assert cap.reasoning_efforts == ("low", "high", "max")


def test_degradation_token_can_be_overridden_per_model() -> None:
    cap = parse_override(
        "fake/flash",
        {"compaction_window": 131_072, "degradation_token": 70_000},
    )
    assert cap.degradation_token == 70_000
    merged = merge_capabilities(cap, lookup_capability("fake", "flash"))
    assert merged.degradation_token == 70_000


def test_degradation_token_must_not_exceed_compaction_window() -> None:
    with pytest.raises(ValueError, match="degradation_token"):
        parse_override(
            "fake/flash",
            {"compaction_window": 131_072, "degradation_token": 200_000},
        )


def test_flash_models_use_a_conservative_compaction_window() -> None:
    """flash 类长窗口模型：真实窗口 1M，压缩按 128K 算。"""
    for provider, model in (
        ("volcengine", "deepseek-v4-1-flash-261017"),
        ("volcengine", "deepseek-v4-flash"),
        ("minimax", "DeepSeek-Flash"),
        ("deepseek", "deepseek-flash"),
        ("zhipu", "glm-5.3-flash"),
    ):
        cap = lookup_capability(provider, model)
        assert cap is not None, model
        assert cap.context_window is not None and cap.context_window > 131_072, model
        assert cap.compaction_window == 131_072, model
        assert cap.degradation_token == 85_000, model


def test_pro_models_keep_the_full_context_window_for_compaction() -> None:
    """pro / 非 flash 型号不登记压缩窗口，保持「窗口多大就按多大压」。"""
    for provider, model in (
        ("volcengine", "deepseek-v4-pro"),
        ("deepseek", "deepseek-v4-pro"),
        ("minimax", "MiniMax-M4"),
    ):
        cap = lookup_capability(provider, model)
        assert cap is not None, model
        assert cap.compaction_window is None, model


def test_lookup_normalizes_provider_alias() -> None:
    """配置里写 zhipu / zhipuai / kimi，查表要归一到 zai / moonshot。"""
    assert normalize_provider("zhipu") == "zai"
    assert normalize_provider("zhipuai") == "zai"
    assert normalize_provider("kimi") == "moonshot"
    assert lookup_capability("zhipu", "glm-5.4") == lookup_capability("zai", "glm-5.4")
    assert lookup_capability("kimi", "kimi-k3") == lookup_capability("moonshot", "kimi-k3")


def test_glm_53_only_accepts_three_levels() -> None:
    """智谱官方：GLM-5.4/5.3 只认 max/high/low，其余报错。"""
    cap = lookup_capability("zhipu", "glm-5.3")
    assert cap is not None
    assert cap.reasoning_efforts == ("max", "high", "low")
    assert cap.thinking == THINKING_ALWAYS
    assert effort_error(cap, "medium") is not None
    assert effort_error(cap, "low") is None


def test_glm_53_flashx_cannot_disable_thinking() -> None:
    """GLM-5.3-FlashX / FlashX-Legal 也是「始终思考」。

    智谱文档只写了 GLM-5.4/5.3/5.3-FLASH 不支持关闭思考，没提 FlashX；
    线上实测厂商回的是「该模型始终思考，不支持关闭思考；请使用 low、high 或 max」
    （见 scripts/probe-model-caps.py 的判决）。
    """
    for model in ("glm-5.3-flashx", "glm-5.3-flashx-legal"):
        cap = lookup_capability("zhipu", model)
        assert cap is not None, model
        assert cap.thinking == THINKING_ALWAYS, model
        assert cap.can_disable_thinking is False, model
        reason = effort_error(cap, EFFORT_OFF)
        assert reason is not None and "强制思考" in reason


def test_glm_45_has_no_effort_levels() -> None:
    """GLM-4.5 及以下不支持 reasoning_effort（官方只说 5.2 及以上支持）。"""
    cap = lookup_capability("zhipu", "glm-4.5")
    assert cap is not None
    assert cap.reasoning_efforts == ()
    assert cap.thinking == THINKING_OPTIONAL
    assert effort_error(cap, "high") is not None


def test_glm_4_does_not_support_thinking() -> None:
    """GLM-4 系列不支持深度思考。"""
    cap = lookup_capability("zhipu", "glm-4")
    assert cap is not None
    assert cap.thinking == THINKING_OFF
    assert cap.effort_options() == []


def test_minimax_m3_has_no_effort_but_can_disable_thinking() -> None:
    """MiniMax 官方矩阵：M3 没有深度调节，但可以关思考。"""
    cap = lookup_capability("minimax", "MiniMax-M3")
    assert cap is not None
    assert cap.reasoning_efforts == ()
    assert cap.thinking == THINKING_OPTIONAL
    assert effort_error(cap, EFFORT_OFF) is None
    assert effort_error(cap, "high") is not None


def test_effort_off_is_rejected_for_forced_thinking_models() -> None:
    """强制思考的型号关不掉思考。"""
    reason = effort_error(lookup_capability("minimax", "MiniMax-M4"), EFFORT_OFF)
    assert reason is not None
    assert "强制思考" in reason


def test_unknown_model_is_rejected_instead_of_silently_sent() -> None:
    """没登记能力的型号：宁可报错，也不要让厂商悄悄忽略参数。"""
    reason = effort_error(None, "high")
    assert reason is not None
    assert "没有登记" in reason


def test_unsupported_level_lists_allowed_levels() -> None:
    """报错要告诉用户这个型号能用哪几档。"""
    reason = effort_error(lookup_capability("zhipu", "glm-5.4"), "xhigh")
    assert reason is not None
    assert "max、high、low" in reason


def test_vendor_payload_translates_levels_and_off() -> None:
    """档位 → reasoning_effort；关思考 → thinking.type=disabled。"""
    assert vendor_payload("high") == {"reasoning_effort": "high"}
    assert vendor_payload(EFFORT_OFF) == {"thinking": {"type": "disabled"}}


def test_capability_from_caps_reads_deployment_caps() -> None:
    caps = ModelCaps(
        context_window=1000,
        compaction_window=900,
        reasoning_efforts=["low", "high"],
        thinking=THINKING_OPTIONAL,
        capability_source="vendor",
    )
    cap = capability_from_caps(caps)
    assert cap is not None
    assert cap.compaction_window == 900
    assert cap.reasoning_efforts == ("low", "high")
    assert cap.can_disable_thinking is True
    assert cap.source == "vendor"
    assert capability_from_caps(None) is None
    assert capability_from_caps(ModelCaps()) is None
    assert capability_from_caps(ModelCaps(compaction_window=131_072)) is not None


def test_parse_override_validates_fields() -> None:
    """models.yaml 的覆盖段写错要当场报错，别静默生效。"""
    with pytest.raises(ValueError, match="context_window"):
        parse_override("zhipu/glm-5.4", {"context_window": 0})
    with pytest.raises(ValueError, match="compaction_window"):
        parse_override("zhipu/glm-5.4", {"compaction_window": 0})
    with pytest.raises(ValueError, match="不能大于 context_window"):
        parse_override(
            "zhipu/glm-5.4",
            {"context_window": 1000, "compaction_window": 2000},
        )
    with pytest.raises(ValueError, match="thinking"):
        parse_override("zhipu/glm-5.4", {"thinking": "sometimes"})
    with pytest.raises(ValueError, match="不在档位列表里"):
        parse_override("zhipu/glm-5.4", {"reasoning_efforts": ["max"], "default_reasoning_effort": "low"})
    with pytest.raises(ValueError, match="off"):
        parse_override("zhipu/glm-5.4", {"reasoning_efforts": ["max", "off"]})
    with pytest.raises(ValueError, match="不认识的字段"):
        parse_override("zhipu/glm-5.4", {"efforts": ["max"]})


def test_parse_override_accepts_valid_entry() -> None:
    cap = parse_override(
        "zhipu/glm-5.4",
        {
            "context_window": 1_000_000,
            "compaction_window": 131_072,
            "reasoning_efforts": ["max", "high"],
            "default_reasoning_effort": "high",
            "thinking": THINKING_ALWAYS,
        },
    )
    assert cap.context_window == 1_000_000
    assert cap.compaction_window == 131_072
    assert cap.reasoning_efforts == ("max", "high")
    assert cap.default_reasoning_effort == "high"


def test_merge_prefers_the_first_layer_that_has_a_value() -> None:
    """显式配置压过内置表：靠前的层优先。"""
    explicit = ModelCapability(
        context_window=131_072, compaction_window=65_536, source="config"
    )
    builtin = ModelCapability(
        context_window=1_048_576, compaction_window=131_072, source="vendor"
    )
    merged = merge_capabilities(explicit, builtin)
    assert merged.context_window == 131_072
    assert merged.compaction_window == 65_536
    assert merged.source == "config"
    # 内置表里显式配置没写的字段要能顶上。
    merged = merge_capabilities(ModelCapability(context_window=131_072), builtin)
    assert merged.max_output_tokens == builtin.max_output_tokens
    assert merged.compaction_window == 131_072

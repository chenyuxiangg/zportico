"""型号能力表：上下文窗口、最大输出、思考强度档位。

数据来自厂商官方文档与线上实测（逐条出处见 `docs/model-capabilities.md`）：
网关自己维护一份静态表，`models.yaml` 顶层的 `model_caps` 段可以覆盖它。

查表顺序（先精确后模糊）：
1. `provider/model` 原样；
2. `provider/<去掉快照后缀的 model>`（`deepseek-v4-1-flash-261017` → `deepseek-v4-1-flash`）；
3. 跨厂商的同名条目（`* / model`）。

思考档位用网关自己的名字（`low` / `medium` / `high` / `xhigh` / `max` 加一个
`off`），发给厂商时按厂商口径翻译：档位 → `reasoning_effort`，关思考 →
`thinking: {"type": "disabled"}`。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

#: 「关闭思考」这一档：网关自己的档位名，厂商那边对应 `thinking.type=disabled`。
EFFORT_OFF = "off"

#: 思考模式。
THINKING_ALWAYS = "always"  # 强制思考，关不掉（M4、GLM-5.4/5.3/5.3-Flash、GLM-4.7…）
THINKING_OPTIONAL = "optional"  # 可开可关（GLM-5.2、DeepSeek、Kimi 大部分…）
THINKING_OFF = "off"  # 不支持思考（GLM-4 系列、Kimi k2.7-code…）

#: 厂商前缀归一：配置里写 `zhipu`/`kimi`，LiteLLM 认 `zai`/`moonshot`。
_PROVIDER_ALIASES: dict[str, str] = {
    "zhipu": "zai",
    "zhipuai": "zai",
    "kimi": "moonshot",
    "minimax": "minimax",
    "deepseek": "deepseek",
    "volcengine": "volcengine",
}


def normalize_provider(provider: str) -> str:
    """厂商名归一（大小写不敏感，别名折叠成 LiteLLM 的前缀）。"""
    name = (provider or "").strip().lower()
    return _PROVIDER_ALIASES.get(name, name)


@dataclass(frozen=True)
class ModelCapability:
    """一个型号的能力。"""

    #: 上下文窗口（token）。
    context_window: int | None = None
    #: 压缩压力窗口（token）：模型最大窗口很大、但长上下文质量会下降时，
    #: 压缩按这个更小的窗口算；None = 用 context_window。
    compaction_window: int | None = None
    #: 退化点 D：实测开始退化的输入 token。None = 未标定，压缩按
    #: min(0.6×context_window, 120,000) 兜底。
    degradation_token: int | None = None
    #: 最大输出（token）。
    max_output_tokens: int | None = None
    #: 支持的思考强度档位，从低到高；空 = 不支持档位。
    reasoning_efforts: tuple[str, ...] = ()
    #: 厂商默认档位（只用于展示，不主动发）。
    default_reasoning_effort: str | None = None
    #: 思考模式：always / optional / off；None = 没登记。
    thinking: str | None = None
    #: 数据出处（文档里逐条标注）。
    source: str = ""

    @property
    def supports_effort(self) -> bool:
        return bool(self.reasoning_efforts)

    @property
    def can_disable_thinking(self) -> bool:
        """能不能关思考：只有「可开可关」的型号才行。"""
        return self.thinking == THINKING_OPTIONAL

    def effort_options(self) -> list[str]:
        """界面上的档位列表：厂商档位 + 「关闭思考」（仅可关思考的型号）。"""
        options = list(self.reasoning_efforts)
        if self.can_disable_thinking:
            options.append(EFFORT_OFF)
        return options


def _cap(
    window: int | None,
    output: int | None,
    efforts: tuple[str, ...] = (),
    default: str | None = None,
    thinking: str | None = THINKING_OFF,
    source: str = "",
    compaction_window: int | None = None,
    degradation_token: int | None = None,
) -> ModelCapability:
    return ModelCapability(
        context_window=window,
        compaction_window=compaction_window,
        degradation_token=degradation_token,
        max_output_tokens=output,
        reasoning_efforts=efforts,
        default_reasoning_effort=default,
        thinking=thinking,
        source=source,
    )


#: MiniMax 官方档位（低→高）。厂商文档写「low–max」，默认 max。
_MINIMAX_EFFORTS = ("low", "medium", "high", "xhigh", "max")

#: DeepSeek 官方文档的 effort 取值是 low/high/max；minimal→low、medium→high、
#: xhigh→high、ultra→max，所以只有这三档是真的不同。
_DEEPSEEK_EFFORTS = ("low", "high", "max")

#: Kimi 实测五档都被接受，k3 上 reasoning 长度随档位单调增长。
_KIMI_EFFORTS = ("low", "medium", "high", "xhigh", "max")

#: 智谱 GLM-5.4/5.3/5.3-Flash/5.3-FlashX 只认 max/high/low。
_GLM53_EFFORTS = ("max", "high", "low")

#: 智谱 GLM-5.2 支持 max/xhigh/high/medium/low/minimal/none，其中 low/medium→high、
#: xhigh→max、none/minimal 是放弃思考 ⇒ 有效档位只有 high 与 max。
_GLM52_EFFORTS = ("max", "high")

#: flash 类长窗口模型的压缩压力窗口。真实窗口是 1M，但 flash 模型在十几万
#: token 后容易「只回计划、不调工具」；压缩按 128K 算（0.75 阈值 = 96K），
#: 避免会话一路涨到几十万 token 才压。Pro / 非 flash 型号不受影响。
_FLASH_COMPACTION_WINDOW = 131_072

#: flash 类模型的初始退化点：最小实测样本 91,246 再留 7% 余量。
#: 线上按部署标定后可在 models.yaml 的 model_caps 段覆盖。
_FLASH_DEGRADATION_TOKEN = 85_000


def _flash_cap(
    window: int | None,
    output: int | None,
    efforts: tuple[str, ...] = (),
    default: str | None = None,
    thinking: str | None = THINKING_OFF,
    source: str = "",
) -> ModelCapability:
    """flash 类长窗口模型：真实窗口照记，压缩压力窗口按 128K 算。"""
    return _cap(
        window,
        output,
        efforts,
        default,
        thinking,
        source,
        compaction_window=_FLASH_COMPACTION_WINDOW,
        degradation_token=_FLASH_DEGRADATION_TOKEN,
    )


_VENDOR = "厂商官方文档"
_PROBED = "线上实测"
_DOCS = "厂商文档 + 线上实测"

#: (归一后的厂商, 型号, 能力)。`*` 表示跨厂商同名条目。
_CAPABILITIES: tuple[tuple[str, str, ModelCapability], ...] = (
    # ---- MiniMax（platform.minimax.io/docs/guides/text-models-matrix）----
    ("minimax", "MiniMax-M4", _cap(1_000_000, 262_144, _MINIMAX_EFFORTS, "max", THINKING_ALWAYS, _VENDOR)),
    ("minimax", "MiniMax-M4-Highspeed", _cap(1_000_000, 262_144, _MINIMAX_EFFORTS, "max", THINKING_ALWAYS, _VENDOR)),
    ("minimax", "MiniMax-M3.1-Flash", _flash_cap(1_000_000, 524_288, _MINIMAX_EFFORTS, "max", THINKING_ALWAYS, _VENDOR)),
    ("minimax", "MiniMax-M3", _cap(1_000_000, 524_288, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("minimax", "DeepSeek-Flash", _flash_cap(1_000_000, 393_216, _MINIMAX_EFFORTS, "high", THINKING_OPTIONAL, _VENDOR)),
    # MiniMax 上的其它 M2.x：官方矩阵没给窗口，留空而不是猜。
    ("minimax", "MiniMax-M2", _cap(None, None, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("minimax", "MiniMax-M2.1", _cap(None, None, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("minimax", "MiniMax-M2.5", _cap(None, None, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("minimax", "MiniMax-M2.7", _cap(None, None, (), None, THINKING_OPTIONAL, _VENDOR)),
    # ---- DeepSeek 官方（api-docs.deepseek.com/guides/thinking_mode）----
    ("deepseek", "deepseek-flash", _flash_cap(1_000_000, 393_216, _DEEPSEEK_EFFORTS, "high", THINKING_OPTIONAL, _DOCS)),
    ("deepseek", "deepseek-v4-pro", _cap(1_000_000, 393_216, _DEEPSEEK_EFFORTS, "high", THINKING_OPTIONAL, _DOCS)),
    ("deepseek", "deepseek-chat", _cap(131_072, 8_192, _DEEPSEEK_EFFORTS, "high", THINKING_OPTIONAL, _DOCS)),
    # ---- Kimi / Moonshot（月之暗面 + 线上实测）----
    ("moonshot", "kimi-k3", _cap(1_048_576, None, _KIMI_EFFORTS, None, THINKING_OPTIONAL, _PROBED)),
    ("moonshot", "kimi-k3.1-pro", _cap(1_048_576, None, _KIMI_EFFORTS, None, THINKING_OPTIONAL, _PROBED)),
    ("moonshot", "kimi-k3.1-pro-highspeed", _cap(1_048_576, None, _KIMI_EFFORTS, None, THINKING_OPTIONAL, _PROBED)),
    ("moonshot", "kimi-latest", _cap(1_048_576, None, _KIMI_EFFORTS, None, THINKING_OPTIONAL, _PROBED)),
    ("moonshot", "kimi-k2.6", _cap(262_144, None, _KIMI_EFFORTS, None, THINKING_OPTIONAL, _PROBED)),
    ("moonshot", "kimi-k2.7-code", _cap(262_144, None, _KIMI_EFFORTS, None, THINKING_ALWAYS, _PROBED)),
    ("moonshot", "kimi-k2.7-code-highspeed", _cap(262_144, None, _KIMI_EFFORTS, None, THINKING_ALWAYS, _PROBED)),
    # ---- 智谱 GLM（docs.bigmodel.cn/cn/guide/capabilities/thinking）----
    ("zai", "glm-5.4", _cap(1_000_000, 131_072, _GLM53_EFFORTS, "max", THINKING_ALWAYS, _VENDOR)),
    ("zai", "glm-5.3", _cap(1_000_000, 131_072, _GLM53_EFFORTS, "max", THINKING_ALWAYS, _VENDOR)),
    ("zai", "glm-5.3-flash", _flash_cap(1_000_000, 131_072, _GLM53_EFFORTS, "max", THINKING_ALWAYS, _VENDOR)),
    ("zai", "glm-5.3-flashx", _flash_cap(1_000_000, 131_072, _GLM53_EFFORTS, "max", THINKING_ALWAYS, _DOCS)),
    ("zai", "glm-5.3-flashx-legal", _flash_cap(1_000_000, 131_072, _GLM53_EFFORTS, "max", THINKING_ALWAYS, _DOCS)),
    ("zai", "glm-5.2", _cap(1_000_000, 131_072, _GLM52_EFFORTS, "max", THINKING_OPTIONAL, _VENDOR)),
    ("zai", "glm-5.1", _cap(200_000, 131_072, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("zai", "glm-5", _cap(200_000, 131_072, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("zai", "glm-5-turbo", _cap(200_000, 131_072, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("zai", "glm-5v-turbo", _cap(200_000, 131_072, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("zai", "glm-4.7", _cap(200_000, 131_072, (), None, THINKING_ALWAYS, _VENDOR)),
    ("zai", "glm-4.7-flash", _flash_cap(200_000, 131_072, (), None, THINKING_ALWAYS, _VENDOR)),
    ("zai", "glm-4.7-flashx", _cap(200_000, 131_072, (), None, THINKING_ALWAYS, _VENDOR)),
    ("zai", "glm-4.6", _cap(128_000, 131_072, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("zai", "glm-4.6v", _cap(128_000, 32_768, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("zai", "glm-4.6v-flash", _cap(128_000, 32_768, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("zai", "glm-4.5", _cap(128_000, 131_072, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("zai", "glm-4.5-air", _cap(128_000, 131_072, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("zai", "glm-4.5-airx", _cap(128_000, 131_072, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("zai", "glm-4.5-flash", _cap(128_000, 98_304, (), None, THINKING_OPTIONAL, _VENDOR)),
    ("zai", "glm-4.5v", _cap(128_000, 131_072, (), None, THINKING_ALWAYS, _VENDOR)),
    ("zai", "glm-4", _cap(128_000, 131_072, (), None, THINKING_OFF, _VENDOR)),
    ("zai", "glm-4-air", _cap(128_000, 131_072, (), None, THINKING_OFF, _VENDOR)),
    ("zai", "glm-4-plus", _cap(128_000, 131_072, (), None, THINKING_OFF, _VENDOR)),
    ("zai", "glm-4-flash", _cap(128_000, 16_384, (), None, THINKING_OFF, _VENDOR)),
    ("zai", "glm-4v", _cap(128_000, 16_384, (), None, THINKING_OFF, _VENDOR)),
    ("zai", "glm-4v-plus", _cap(128_000, 16_384, (), None, THINKING_OFF, _VENDOR)),
    ("zai", "glm-4v-flash", _cap(128_000, 16_384, (), None, THINKING_OFF, _VENDOR)),
    ("zai", "glm-4-long", _cap(1_000_000, 4_096, (), None, THINKING_OFF, _VENDOR)),
    # ---- 火山方舟（volcengine.com/docs/ark/deepseek-v4-1-flash）----
    ("volcengine", "deepseek-v4-1-flash", _flash_cap(1_048_576, 393_216, _DEEPSEEK_EFFORTS, "high", THINKING_OPTIONAL, _DOCS)),
    ("volcengine", "deepseek-v4-1-flash-1214", _flash_cap(1_048_576, 393_216, _DEEPSEEK_EFFORTS, "high", THINKING_OPTIONAL, _DOCS)),
    ("volcengine", "deepseek-v4-1-flash-economy", _flash_cap(1_048_576, 393_216, _DEEPSEEK_EFFORTS, "high", THINKING_OPTIONAL, _DOCS)),
    ("volcengine", "deepseek-v4-pro", _cap(1_048_576, 393_216, _DEEPSEEK_EFFORTS, "high", THINKING_OPTIONAL, _DOCS)),
    ("volcengine", "deepseek-v4-flash", _flash_cap(1_048_576, 393_216, _DEEPSEEK_EFFORTS, "high", THINKING_OPTIONAL, _DOCS)),
)

#: 快照后缀：`-261017`、`-1214`、`-250414`。
_SNAPSHOT_SUFFIX_RE = re.compile(r"-\d{4,}$")


def normalize_model_id(model_id: str) -> str:
    """去掉型号末尾的快照/版本数字后缀。

    `deepseek-v4-1-flash-261017` → `deepseek-v4-1-flash`；
    `claude-3-5-sonnet-20241022` → `claude-3-5-sonnet`。

    只去掉**纯数字**后缀（4 位以上），像 `-32b`、`-4o` 这种带字母的型号名不受影响。
    """
    return _SNAPSHOT_SUFFIX_RE.sub("", (model_id or "").strip())


def _index() -> dict[tuple[str, str], ModelCapability]:
    return {(provider, model): cap for provider, model, cap in _CAPABILITIES}


_INDEX = _index()


def lookup_capability(provider: str, model_id: str) -> ModelCapability | None:
    """查一个型号的能力；查不到返回 None（= 没有登记能力数据）。"""
    name = (provider or "").strip().lower()
    model = (model_id or "").strip()
    if not model:
        return None
    normalized_provider = normalize_provider(name)
    for key_provider, key_model in (
        (normalized_provider, model),
        (normalized_provider, normalize_model_id(model)),
        ("*", model),
        ("*", normalize_model_id(model)),
    ):
        found = _INDEX.get((key_provider, key_model))
        if found is not None:
            return found
    return None


def capability_from_caps(caps: Any) -> ModelCapability | None:
    """把部署上的 caps 读成能力对象；没登记过能力时返回 None。"""
    if caps is None:
        return None
    efforts = tuple(getattr(caps, "reasoning_efforts", ()) or ())
    thinking = getattr(caps, "thinking", None)
    window = getattr(caps, "context_window", None)
    compaction = getattr(caps, "compaction_window", None)
    degradation = getattr(caps, "degradation_token", None)
    output = getattr(caps, "max_output_tokens", None)
    default = getattr(caps, "default_reasoning_effort", None)
    source = getattr(caps, "capability_source", None)
    if not (efforts or thinking or window or compaction or degradation or output):
        return None
    return ModelCapability(
        context_window=window,
        compaction_window=compaction,
        degradation_token=degradation,
        max_output_tokens=output,
        reasoning_efforts=efforts,
        default_reasoning_effort=default,
        thinking=thinking,
        source=source or "",
    )


def effort_error(capability: ModelCapability | None, effort: str) -> str | None:
    """这个档位能不能用；不能就返回一句给用户看的原因。

    返回 None 表示可以。未知型号一律拒绝：宁可报错，也不要让用户以为在
    高强度档位上跑、实际厂商那边悄悄忽略了参数。
    """
    value = (effort or "").strip().lower()
    if not value:
        return None
    if capability is None or (
        not capability.reasoning_efforts and capability.thinking is None
    ):
        return (
            f"型号没有登记思考能力数据，不知道它支持哪些档位（当前档位：{value}）；"
            "请在 models.yaml 的 model_caps 段登记，或去掉 reasoning_effort"
        )
    if value == EFFORT_OFF:
        if capability.can_disable_thinking:
            return None
        if capability.thinking == THINKING_ALWAYS:
            return "该型号强制思考，不能关闭"
        return "该型号不支持思考，没有档位可选"
    if not capability.reasoning_efforts:
        return "该型号不支持思考强度档位"
    if value not in capability.reasoning_efforts:
        allowed = "、".join(capability.reasoning_efforts)
        return f"该型号不支持档位 {value}（可选：{allowed}）"
    return None


def vendor_payload(effort: str) -> dict[str, Any]:
    """把网关档位翻译成厂商参数。

    档位 → `reasoning_effort`；关思考 → `thinking: {"type": "disabled"}`。

    这两个字段一律走 `extra_body`：LiteLLM 按厂商白名单过滤顶层参数，
    zai（GLM-5.4/4.5）、volcengine、minimax/DeepSeek-Flash 的顶层
    `reasoning_effort` 会被它直接丢掉或报错；DeepSeek 官方文档也明确
    `thinking` 必须放在 `extra_body` 里。
    """
    value = (effort or "").strip().lower()
    if value == EFFORT_OFF:
        return {"thinking": {"type": "disabled"}}
    return {"reasoning_effort": value}


#: models.yaml 的 model_caps 段允许写的字段。
_OVERRIDE_FIELDS = (
    "context_window",
    "compaction_window",
    "degradation_token",
    "max_output_tokens",
    "reasoning_efforts",
    "default_reasoning_effort",
    "thinking",
)

_THINKING_VALUES = (THINKING_ALWAYS, THINKING_OPTIONAL, THINKING_OFF)


def parse_override(name: str, raw: dict[str, Any]) -> ModelCapability:
    """校验 models.yaml 里 model_caps 的一条，返回能力对象。

    字段非法就抛 ValueError（调用方把它包成配置错误）。
    """
    if not isinstance(raw, dict):
        raise ValueError(f"model_caps[{name}] 必须是一个映射")
    unknown = sorted(set(raw) - set(_OVERRIDE_FIELDS))
    if unknown:
        raise ValueError(
            f"model_caps[{name}] 有不认识的字段：{'、'.join(unknown)}"
            f"（可用：{'、'.join(_OVERRIDE_FIELDS)}）"
        )
    window = raw.get("context_window")
    if window is not None:
        if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
            raise ValueError(f"model_caps[{name}].context_window 必须是正整数 token 数")
    compaction = raw.get("compaction_window")
    if compaction is not None:
        if not isinstance(compaction, int) or isinstance(compaction, bool) or compaction <= 0:
            raise ValueError(
                f"model_caps[{name}].compaction_window 必须是正整数 token 数"
            )
        if window is not None and compaction > window:
            raise ValueError(
                f"model_caps[{name}].compaction_window 不能大于 context_window"
            )
    degradation = raw.get("degradation_token")
    if degradation is not None:
        if not isinstance(degradation, int) or isinstance(degradation, bool) or degradation <= 0:
            raise ValueError(
                f"model_caps[{name}].degradation_token 必须是正整数 token 数"
            )
        if compaction is not None and degradation > compaction:
            raise ValueError(
                f"model_caps[{name}].degradation_token 不能大于 compaction_window"
            )
    output = raw.get("max_output_tokens")
    if output is not None:
        if not isinstance(output, int) or isinstance(output, bool) or output <= 0:
            raise ValueError(f"model_caps[{name}].max_output_tokens 必须是正整数 token 数")
    efforts_raw = raw.get("reasoning_efforts")
    efforts: tuple[str, ...] = ()
    if efforts_raw is not None:
        if not isinstance(efforts_raw, list) or not all(
            isinstance(item, str) and item.strip() for item in efforts_raw
        ):
            raise ValueError(f"model_caps[{name}].reasoning_efforts 必须是非空字符串的列表")
        efforts = tuple(item.strip().lower() for item in efforts_raw)
        if len(set(efforts)) != len(efforts):
            raise ValueError(f"model_caps[{name}].reasoning_efforts 里有重复档位")
        if EFFORT_OFF in efforts:
            raise ValueError(
                f"model_caps[{name}].reasoning_efforts 不能写 {EFFORT_OFF}："
                "关思考由 thinking 字段决定"
            )
    default = raw.get("default_reasoning_effort")
    if default is not None:
        if not isinstance(default, str) or not default.strip():
            raise ValueError(f"model_caps[{name}].default_reasoning_effort 必须是非空字符串")
        default = default.strip().lower()
        if efforts and default not in efforts:
            raise ValueError(
                f"model_caps[{name}].default_reasoning_effort={default} 不在档位列表里"
            )
    thinking = raw.get("thinking")
    if thinking is not None:
        if thinking not in _THINKING_VALUES:
            raise ValueError(
                f"model_caps[{name}].thinking 只能是 {'、'.join(_THINKING_VALUES)}"
            )
    return ModelCapability(
        context_window=window,
        compaction_window=compaction,
        degradation_token=degradation,
        max_output_tokens=output,
        reasoning_efforts=efforts,
        default_reasoning_effort=default,
        thinking=thinking,
        source="config",
    )


def merge_capabilities(*layers: ModelCapability | None) -> ModelCapability:
    """按优先级从高到低合并能力（靠前的层优先），没写的字段往下取。"""
    merged = ModelCapability()
    for layer in layers:
        if layer is None:
            continue
        # 已经有的值不再被后面的层覆盖：靠前的层优先。
        merged = ModelCapability(
            context_window=merged.context_window or layer.context_window,
            compaction_window=merged.compaction_window or layer.compaction_window,
            degradation_token=merged.degradation_token or layer.degradation_token,
            max_output_tokens=merged.max_output_tokens or layer.max_output_tokens,
            reasoning_efforts=merged.reasoning_efforts or layer.reasoning_efforts,
            default_reasoning_effort=(
                merged.default_reasoning_effort or layer.default_reasoning_effort
            ),
            thinking=merged.thinking or layer.thinking,
            source=merged.source or layer.source,
        )
    return merged

"""规范协议：条目（items）+ 语义事件。

这是客户端与网关之间的线上协议，也是插件之间传递的统一表示；
厂商私有字段一律放在 `vendor` 里按命名空间透传。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, SecretStr


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class InboxClaim:
    """收件箱能力（`session_inbox`）在步骤边界领取到的一批插话。

    `items` 进当前轮；`claim_id` 用来在下一步开始时**落定**、在轮次提前结束时
    **放回**——领取不等于删掉，崩溃后仍可恢复。`claim_id` 为 None 表示这个能力
    不做领取记账（老式实现），管线只管把条目插进去。
    """

    items: list[Item] = field(default_factory=list)
    claim_id: str | None = None


class ContentPart(BaseModel):
    type: Literal["text", "image", "audio", "file"] = "text"
    text: str | None = None
    url: str | None = None
    data: str | None = None  # base64
    mime_type: str | None = None
    vendor: dict[str, Any] = Field(default_factory=dict)


class Item(BaseModel):
    type: Literal["message", "function_call", "function_call_output", "reasoning"]
    role: Literal["system", "user", "assistant", "tool"] | None = None
    content: list[ContentPart] = Field(default_factory=list)
    call_id: str | None = None
    name: str | None = None
    arguments: dict[str, Any] | None = None
    vendor: dict[str, Any] = Field(default_factory=dict)
    id: str | None = None

    def text(self) -> str:
        return "".join(p.text or "" for p in self.content if p.type == "text")


class ToolDef(BaseModel):
    name: str
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)  # JSON Schema
    requires_approval: bool = False
    vendor: dict[str, Any] = Field(default_factory=dict)


class SamplingParams(BaseModel):
    temperature: float | None = None
    top_p: float | None = None
    max_output_tokens: int | None = None
    stop: list[str] = Field(default_factory=list)
    response_format: dict[str, Any] | None = None
    reasoning_effort: str | None = None
    vendor: dict[str, Any] = Field(default_factory=dict)


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    #: 缓存写入里 TTL = 5min 的那部分；厂商不分档时留 0（全部按 `cache_write_tokens` 计）。
    cache_write_5m_tokens: int = 0
    #: 缓存写入里 TTL = 1h 的那部分（Kimi / Anthropic 会分开回报，价格是 5min 档的近两倍）。
    cache_write_1h_tokens: int = 0
    source: Literal["provider", "estimated"] = "provider"
    cost_usd: float | None = None
    #: `cost_usd` 的币种（meter 的 pricing.currency）；缺省按 USD 解释。
    cost_currency: str | None = None
    price_version: str | None = None
    injected_memory_tokens: int = 0
    injected_kb_tokens: int = 0


class ModelCaps(BaseModel):
    context_window: int | None = None
    #: 压缩压力窗口（token）：模型真实窗口很大、但长上下文质量会下降时，
    #: 压缩按这个更小的窗口算；None = 跟 context_window 一致。
    compaction_window: int | None = None
    #: 退化点 D：实测开始退化的输入 token；None = 未标定。
    degradation_token: int | None = None
    max_output_tokens: int | None = None
    streaming: bool = True
    tools: bool = False
    parallel_tools: bool = False
    vision: bool = False
    audio: bool = False
    pdf: bool = False
    reasoning: bool = False
    json_schema: bool = False
    prompt_caching: bool = False
    pricing: dict[str, Any] | None = None
    #: 思考强度档位（低→高）；空 = 该型号不支持档位。
    reasoning_efforts: list[str] = Field(default_factory=list)
    #: 厂商默认档位（只展示，不主动发）。
    default_reasoning_effort: str | None = None
    #: 思考模式：always（强制思考）/ optional（可开可关）/ off（不支持）。
    thinking: str | None = None
    #: 能力数据出处：vendor（厂商文档）/ probe（线上实测）/ config（models.yaml）。
    capability_source: str | None = None

    def supports(self, cap: str) -> bool | None:
        """返回是否支持某能力；未声明（None）时返回 None，由调用方决定是否放行。"""
        value = getattr(self, cap, None)
        return value if isinstance(value, bool) else None


class Deployment(BaseModel):
    """模型注册表里的一条部署：厂商 + 模型名 + 优先级。"""

    provider: str
    model: str
    priority: int = 100
    tags: list[str] = Field(default_factory=list)
    adapter: str | None = None  # 指定适配器插件 id；缺省用 capabilities.llm_provider
    base_url: str | None = None
    caps: ModelCaps | None = None
    enabled: bool = True

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model}"


class SystemBlock(BaseModel):
    """注入到系统提示词的具名块。

    稳定排序（order, name）让注入顺序可预测，从而命中厂商的提示缓存。
    """

    name: str
    text: str
    order: int = 100
    source: str | None = None
    budget_tokens: int | None = None
    #: 这块提示词在散文里点名要求模型使用的工具名。
    #: 闸门（`_check_tool_consistency`）据此判「宣传了但请求里没有」——`tool:*` 块
    #: 靠块名就能对上，散文块（行为准则、技能目录）不行，只能由作者显式声明。
    #: 只在作者确实知道这一轮的工具集时才填；拿不准就留空（宁可少查，不误报）。
    advertises: list[str] = Field(default_factory=list)


class CanonicalRequest(BaseModel):
    id: str
    trace_id: str
    conversation_id: str | None = None
    model: str  # 别名，或 provider/model
    items: list[Item] = Field(default_factory=list)
    tools: list[ToolDef] = Field(default_factory=list)
    params: SamplingParams = Field(default_factory=SamplingParams)
    stream: bool = True
    required_caps: set[str] = Field(default_factory=set)
    metadata: dict[str, Any] = Field(default_factory=dict)
    system_blocks: list[SystemBlock] = Field(default_factory=list)
    deployment: Deployment | None = None
    #: 请求级配置：直接指定这一轮用哪个部署，不查注册表别名。
    #: 只在本次请求内有效，不写回配置，也不改会话上记的别名。
    deployment_override: Deployment | None = None
    #: 请求级凭证：厂商 → 已解析的密钥明文。
    #: 用 SecretStr 包住：`str()` 与 `model_dump(mode="json")` 都是星号，
    #: 只有显式 `get_secret_value()` 才拿得到，所以留痕、序列化、日志都不会带出明文。
    credentials: dict[str, SecretStr] = Field(default_factory=dict)
    #: 请求级超时（秒）；None 表示用适配器自己的默认值。
    timeout_s: float | None = None
    #: 请求级透传字段：合并进厂商请求体（`extra_body`）。
    request_vendor: dict[str, Any] = Field(default_factory=dict)

    def last_user_text(self) -> str:
        for item in reversed(self.items):
            if item.type == "message" and item.role == "user":
                return item.text()
        return ""

    @property
    def namespace(self) -> str:
        return str(self.metadata.get("namespace") or self.conversation_id or "default")

    def with_system_block(
        self,
        name: str,
        text: str,
        *,
        budget_tokens: int | None = None,
        order: int = 100,
        source: str | None = None,
        advertises: list[str] | None = None,
    ) -> CanonicalRequest:
        """返回替换了同名块的新请求（不修改原对象）。"""
        clone = self.model_copy(deep=True)
        blocks = [b for b in clone.system_blocks if b.name != name]
        blocks.append(
            SystemBlock(
                name=name,
                text=text,
                order=order,
                source=source,
                budget_tokens=budget_tokens,
                advertises=list(advertises or []),
            )
        )
        clone.system_blocks = sorted(blocks, key=lambda b: (b.order, b.name))
        return clone

    def for_deployment(self, deployment: Deployment) -> CanonicalRequest:
        clone = self.model_copy(deep=True)
        clone.deployment = deployment
        clone.model = deployment.key
        return clone


EventType = Literal[
    "start",
    "text.delta",
    "text.done",
    "reasoning.delta",
    "reasoning.done",
    "tool_call.delta",
    "tool_call.done",
    "tool.approval_required",
    "tool.human_input_required",
    "tool.start",
    "tool_result",
    "usage",
    "citation",
    "error",
    "end",
]


class StreamEvent(BaseModel):
    """语义事件。`seq` 由内核在一次生成内单调递增。"""

    type: EventType
    seq: int = 0
    index: int = 0
    text: str | None = None
    usage: Usage | None = None
    raw: dict[str, Any] | None = None  # 原始厂商事件，便于调试与透传
    request_id: str | None = None
    model: str | None = None
    provider: str | None = None
    call_id: str | None = None
    name: str | None = None
    arguments: dict[str, Any] | None = None
    output: Any | None = None
    status: str | None = None
    #: 工具结果的展示元数据（path / diff / exit_code …），只给界面，不回灌模型。
    meta: dict[str, Any] | None = None
    #: 工具失败时的结构化错误 `{ name, code, reason? }`（判据 11）。
    error: dict[str, Any] | None = None
    finish_reason: str | None = None
    code: str | None = None
    message: str | None = None
    retryable: bool | None = None
    citation: dict[str, Any] | None = None


class CanonicalResponse(BaseModel):
    request_id: str
    trace_id: str | None = None
    conversation_id: str | None = None
    alias: str | None = None
    provider: str | None = None
    model: str | None = None
    items: list[Item] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    finish_reason: str | None = None
    status: Literal["completed", "cancelled", "failed"] = "completed"
    ttft_ms: int | None = None
    latency_ms: int | None = None
    attempts: int = 1
    error: dict[str, Any] | None = None


class UsageRecord(BaseModel):
    """计量记录：`meter` 能力 `record()` 的入参，也是 usage_events 表的行模型。"""

    request_id: str
    ts: datetime = Field(default_factory=utcnow)
    trace_id: str | None = None
    conversation_id: str | None = None
    task_id: str | None = None
    node_id: str | None = None
    client: str | None = None
    endpoint: str | None = None
    alias: str | None = None
    provider: str
    model: str
    usage: Usage = Field(default_factory=Usage)
    status: Literal["completed", "cancelled", "failed"] = "completed"
    ttft_ms: int | None = None
    latency_ms: int | None = None
    retries: int = 0
    cost_usd: float | None = None
    #: `cost_usd` 的币种（等同 Usage.cost_currency，币种由 meter 的 pricing.currency 决定）
    cost_currency: str | None = None
    price_version: str | None = None


class RequestContext(BaseModel):
    request_id: str
    trace_id: str
    client: str = "web"
    endpoint: str = "chat.stream"
    method: str = "POST"
    path: str = ""
    conversation_id: str | None = None
    started_at: datetime = Field(default_factory=utcnow)
    metadata: dict[str, Any] = Field(default_factory=dict)

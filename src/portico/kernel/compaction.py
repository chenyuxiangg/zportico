"""上下文压缩：机制层的契约。

对标 deepseek-harness 的 `packages/compaction`：压缩是一个**独立能力**，
不是 agent 主干的一部分；它只在两种情况下被触发：

- `pressure`：token 压力上升到阈值（预估超过窗口的某个比例）；
- `context-overflow`：上游确认上下文溢出（已经报错，此时要比压力触发更激进）。

被压缩的内容**只写日志、不进 surface**：模型这一轮不再看到它，但事件流里
留有痕迹（裁了多少、留下什么），这样"模型到底看到了什么"始终可审计。

这个模块只定义契约与默认策略；具体怎么裁由插件实现（能力名 `context_compactor`）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Literal

from .types import CanonicalRequest, ContentPart, Item

#: 触发原因。`pressure` 是"快要满了"，`context-overflow` 是"已经满了"。
CompactionTrigger = Literal["pressure", "context-overflow"]

#: 能力名：插件实现它，内核在请求管线的指定位置调用。
COMPACTOR_CAPABILITY = "context_compactor"


@dataclass
class CompactionPolicy:
    """压缩策略：什么时候压、压到什么程度。

    阈值都按"窗口的比例"表达，这样换模型不用重配。
    """

    #: 预估 token 超过窗口的这个比例就压（留出余量给模型输出与系统块）。
    pressure_ratio: float = 0.75
    #: 溢出后的重试：预留输出空间按窗口的这个比例算。
    output_reserve_ratio: float = 0.15
    #: 至少保留最近多少条消息（含工具调用/结果，保证配对完整）。
    keep_recent_items: int = 8
    #: 压缩后至少要留下这么多条，否则不压（压了也没意义）。
    min_kept_items: int = 4

    def budget_for(self, context_window: int) -> int:
        """给历史内容留的 token 预算。"""
        reserve = int(context_window * self.output_reserve_ratio)
        return max(1, context_window - reserve)

    def should_compact(self, estimated_tokens: int, context_window: int) -> bool:
        if estimated_tokens <= 0 or context_window <= 0:
            return False
        return estimated_tokens >= int(context_window * self.pressure_ratio)


@dataclass
class CompactionResult:
    """一次压缩的结果。

    `request` 是压缩后的请求（未压缩时就是原请求）。
    `dropped` 是被裁掉的条目留痕，会进事件流。
    """

    request: CanonicalRequest
    dropped: list[dict[str, Any]] = field(default_factory=list)
    kept_items: int = 0
    estimated_tokens_before: int = 0
    estimated_tokens_after: int = 0
    context_window: int = 0
    trigger: CompactionTrigger = "pressure"
    #: 模型生成的摘要 checkpoint；为空表示走裁剪或未压缩。
    summary_text: str | None = None

    @property
    def compacted(self) -> bool:
        return bool(self.dropped)

    def summary(self) -> dict[str, Any]:
        """进事件流的留痕摘要。"""
        return {
            "trigger": self.trigger,
            "dropped_count": len(self.dropped),
            "kept_items": self.kept_items,
            "estimated_tokens_before": self.estimated_tokens_before,
            "estimated_tokens_after": self.estimated_tokens_after,
            "context_window": self.context_window,
            "summarized": bool(self.summary_text),
            "summary_chars": len(self.summary_text or ""),
            "dropped": self.dropped,
        }


# ---------- token 估算 ----------

#: 非文本片段的 token 估值：图片/音频比文字贵得多，估不准就按上限算。
_IMAGE_TOKEN_ESTIMATE = 1500
_AUDIO_TOKEN_ESTIMATE = 1000
_FILE_TOKEN_ESTIMATE = 1000

#: 一个中文字约多少 token：实测智谱 glm-4.7 约 0.60（早期按 1.0 估，高估 1.5~1.7 倍）。
_CJK_TOKENS_PER_CHAR = 0.6


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0xF900 <= code <= 0xFAFF
        or 0x3000 <= code <= 0x303F
        or 0xFF00 <= code <= 0xFFEF
    )


def estimate_text_tokens(text: str) -> int:
    """粗估一段文本的 token 数。

    系数是**实测标定**出来的（对智谱 glm-4.7 的真实 usage 比值）：

    - 中文：真实约 0.60 token/字（GLM 的分词器对中文比英文 denser）；
    - ASCII：约 1 token / 4 字符。

    早期版本按「CJK 逐字 1 token」估，对中文高估约 1.5~1.7 倍——
    压缩会因此过度裁剪，把还能装下的历史丢掉。按真实比例估更贴近厂商口径。

    与 `meter.sqlite` 的兜底估算**故意不同口径**：计量那边宁可高估也别少算钱，
    压缩这边估准才不会白丢上下文。两边各按自己的用途取系数。
    """
    if not text:
        return 0
    cjk = 0
    ascii_chars = 0
    other = 0
    for ch in text:
        if ch.isascii():
            ascii_chars += 1
        elif _is_cjk(ch):
            cjk += 1
        else:
            other += 1
    return int(math.ceil(cjk * _CJK_TOKENS_PER_CHAR + other + ascii_chars / 4))


def estimate_part_tokens(part: ContentPart) -> int:
    """一个内容片段的 token 估值。"""
    if part.type == "text":
        return estimate_text_tokens(part.text or "")
    if part.type == "image":
        return _IMAGE_TOKEN_ESTIMATE
    if part.type == "audio":
        return _AUDIO_TOKEN_ESTIMATE
    return _FILE_TOKEN_ESTIMATE


def estimate_item_tokens(item: Item) -> int:
    """一条消息的 token 估值（正文 + 工具参数）。"""
    total = sum(estimate_part_tokens(part) for part in item.content)
    if item.arguments:
        total += estimate_text_tokens(str(item.arguments))
    return total


def estimate_request_tokens(req: CanonicalRequest) -> int:
    """整个请求的 token 估值：系统块 + 消息 + 工具定义。"""
    total = sum(estimate_text_tokens(block.text) for block in req.system_blocks)
    total += sum(estimate_item_tokens(item) for item in req.items)
    for tool in req.tools:
        total += estimate_text_tokens(tool.name + tool.description)
        if tool.parameters:
            total += estimate_text_tokens(str(tool.parameters))
    return total


# ---------- 选择保留哪些 ----------

#: 工具调用与其结果必须成对出现：单独留下 function_call 会让上游报错。
def _pair_key(item: Item) -> str | None:
    if item.type in ("function_call", "function_call_output"):
        return item.call_id or item.name
    return None


def select_keep_slice(
    items: list[Item],
    *,
    budget: int,
    keep_recent_items: int,
    min_kept_items: int,
) -> tuple[int, int]:
    """选出要保留的区间，返回 `(起始下标, 估算 token 数)`。

    规则：

    1. 从后往前累积，直到超过预算——保住最近的内容；
    2. 至少保留 `keep_recent_items` 条；
    3. 工具调用与结果必须成对：切点若落在配对中间，向前扩到配对边界。
    """
    if not items:
        return 0, 0
    costs = [estimate_item_tokens(item) for item in items]

    # 从后往前累积，直到再收一条就超预算为止——保住最近的内容。
    # min_kept_items 是硬下限：哪怕超预算也要留下这么多条。
    start = len(items)
    total = 0
    for index in range(len(items) - 1, -1, -1):
        kept_count = len(items) - index
        # min_kept_items 是硬下限：哪怕超预算也要留下这么多条。
        if kept_count > min_kept_items and total + costs[index] > budget:
            break
        total += costs[index]
        start = index
        # 已经收够 keep_recent_items 条且也收够了预算，可以停了。
        # 但 min_kept_items 是硬下限，不能在这里提前收工。
        if kept_count >= max(keep_recent_items, min_kept_items) and total >= budget:
            break
    if start >= len(items):
        start = len(items) - 1
        total = costs[start]

    # 工具配对：切点不能把 function_call 和它的结果分开。
    for _ in range(len(items)):
        boundary = start
        # 切点之后的第一条若是 function_call_output，它的配对调用必须一起留下。
        while boundary < len(items):
            key = _pair_key(items[boundary])
            if key is None:
                break
            partner = None
            for j in range(boundary - 1, -1, -1):
                if _pair_key(items[j]) == key:
                    partner = j
                    break
            if partner is None:
                break
            boundary = partner
        if boundary == start:
            break
        start = boundary
        total = sum(costs[start:])
    return start, total


def dropped_records(items: list[Item], start: int) -> list[dict[str, Any]]:
    """被裁掉的条目的留痕（不进模型，只进事件流）。

    `action` 说明是「整条丢掉」还是「正文截短」，与 `type`（条目类型）分开。
    """
    records: list[dict[str, Any]] = []
    for index, item in enumerate(items[:start]):
        records.append(
            {
                "action": "drop",
                "index": index,
                "type": item.type,
                "role": item.role,
                "name": item.name,
                "call_id": item.call_id,
                "chars": len(item.text()),
                "estimated_tokens": estimate_item_tokens(item),
            }
        )
    return records


def truncate_oversized_items(
    items: list[Item],
    *,
    budget: int,
    keep_tail_items: int,
    protected_indexes: set[int] | None = None,
) -> tuple[list[Item], list[dict[str, Any]]]:
    """保底内容本身就超预算时，截断最长消息的正文。

    单条消息可能比整个窗口还大（用户贴了一大段、工具返回了巨量输出）。
    这时再怎么丢历史也装不下，只能把那条消息的正文截短——对应 dsh 的
    `compaction-tool-result-pruner`。

    返回 `(裁剪后的条目, 截断留痕)`。留痕说明哪条被截了多少。
    """
    if not items:
        return items, []
    costs = [estimate_item_tokens(item) for item in items]
    total = sum(costs)
    if total <= budget:
        return items, []

    # 所有超长的消息都可能是候选——包括最近的几条：
    # 保护区不是绝对的，里面某条自己就比窗口还大时，照样得截。
    protected = protected_indexes or set()
    candidates = [
        (index, costs[index])
        for index in range(len(items))
        if costs[index] > 0 and index not in protected
    ]
    if not candidates:
        return items, []

    truncated: list[dict[str, Any]] = []
    result = list(items)
    # 先截旧的、再截长的：越久远的内容越该让位给用户刚说的话。
    protected_from = max(0, len(items) - keep_tail_items)
    ordered = sorted(candidates, key=lambda pair: (pair[0] >= protected_from, -pair[1]))
    for index, _cost in ordered:
        over = total - budget
        if over <= 0:
            break
        item = result[index]
        # 只截文本正文；工具调用与结果不截（截了会破坏配对语义）。
        if item.type != "message":
            continue
        text_parts = [part for part in item.content if part.type == "text"]
        if not text_parts:
            continue
        current = estimate_item_tokens(item)
        if current <= 0:
            continue
        # 要削掉的量：略多削一点，留出余量。
        ratio = max(0.0, min(1.0, (current - over) / current))
        keep_ratio = max(0.0, ratio - 0.05)
        new_item = item.model_copy(deep=True)
        for part in new_item.content:
            if part.type != "text" or not part.text:
                continue
            keep_chars = int(len(part.text) * keep_ratio)
            part.text = part.text[:keep_chars] + "…（内容已被压缩截断）"
        new_cost = estimate_item_tokens(new_item)
        if new_cost >= current:
            continue
        result[index] = new_item
        truncated.append(
            {
                "action": "truncate",
                "index": index,
                "type": item.type,
                "role": item.role,
                "chars_before": len(item.text()),
                "chars_after": len(new_item.text()),
                "estimated_tokens_before": current,
                "estimated_tokens_after": new_cost,
            }
        )
        total = sum(estimate_item_tokens(i) for i in result)
    return result, truncated

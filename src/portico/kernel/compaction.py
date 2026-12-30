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
    #: 这一轮真正塞进模型上下文的 checkpoint 全文（摘要 + 决策账本 + 句柄）。
    #: 只用于落库诊断：压缩后模型看到什么、文风是否被摘要把带歪，以前查不到。
    checkpoint_text: str | None = None
    #: 窗口这个数字的来源：`caps` / `catalog` / `config` / `fallback`。
    #: `fallback` 表示是猜的——猜的窗口不拿它当裁内容的依据。
    context_window_source: str = ""
    #: 分层留痕（HLCC）：每层省了多少、钉住/句柄各几条。
    #: 为空表示这次压缩没走分层（或没压）。
    layers: dict[str, Any] = field(default_factory=dict)

    @property
    def compacted(self) -> bool:
        return bool(self.dropped)

    def summary(self) -> dict[str, Any]:
        """进事件流的留痕摘要。"""
        payload = {
            "trigger": self.trigger,
            "dropped_count": len(self.dropped),
            "kept_items": self.kept_items,
            "estimated_tokens_before": self.estimated_tokens_before,
            "estimated_tokens_after": self.estimated_tokens_after,
            "context_window": self.context_window,
            "context_window_source": self.context_window_source,
            "summarized": bool(self.summary_text),
            "summary_chars": len(self.summary_text or ""),
            "dropped": self.dropped,
        }
        if self.layers:
            payload["layers"] = self.layers
        return payload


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


def pair_indexes(items: list[Item], index: int) -> set[int]:
    """一条工具调用/结果在历史里的配对项：二者必须同进退。"""
    item = items[index]
    if item.type not in ("function_call", "function_call_output") or not item.call_id:
        return {index}
    partner: int | None = None
    for at, other in enumerate(items):
        if at == index or other.call_id != item.call_id:
            continue
        if other.type in ("function_call", "function_call_output"):
            partner = at
            break
    return {index} if partner is None else {index, partner}


def select_keep_set(
    items: list[Item],
    *,
    budget: int,
    keep_recent_items: int,
    min_kept_items: int,
    pins: set[int] | None = None,
    pin_budget: int = 0,
) -> tuple[set[int], int]:
    """选出要保留的下标集合：近端窗口 + 钉住集。

    与 `select_keep_slice()` 的区别是「保最近的」不再是唯一规则：热度够高的
    旧条目（当前编辑目标、用户点名的文件）会被钉住，即使它在窗口之外。

    预算怎么分：

    1. 近端窗口先按 `budget` 正常切（保住「最近发生了什么」，不受钉住集影响）；
    2. 钉住集**额外**占用 `pin_budget`（默认窗口的 25%），只补窗口外的条目；
    3. 两边都做工具配对扩展，最后返回并集与总 token 估算。

    总量上界是 `budget + pin_budget`（默认 0.6 + 0.25 = 窗口的 85%），刚好等于
    插件里 `recompact_ratio` 的默认值：压一次之后允许涨到 85% 再压，不会每轮
    都改写前缀。若把钉住集从近端预算里扣，尾巴会被挤短，反而丢掉「刚读过
    的那几段」——那是模型下一步最可能用的东西。
    """
    pins = pins or set()
    costs = [estimate_item_tokens(item) for item in items]

    start, tail_tokens = select_keep_slice(
        items,
        budget=budget,
        keep_recent_items=keep_recent_items,
        min_kept_items=min_kept_items,
    )
    kept = set(range(start, len(items)))
    pin_spent = 0
    for index in sorted(pins):
        if not 0 <= index < len(items) or index in kept:
            continue
        pair = {at for at in pair_indexes(items, index) if 0 <= at < len(items)}
        extra = sum(costs[at] for at in pair if at not in kept)
        if extra <= 0:
            continue
        if pin_budget > 0 and pin_spent + extra > pin_budget:
            continue
        kept |= pair
        pin_spent += extra
    return kept, tail_tokens + pin_spent


def dropped_records_for(items: list[Item], kept: set[int]) -> list[dict[str, Any]]:
    """按「保留集合」给被裁掉的条目留痕（`dropped_records` 的下标版）。"""
    records: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if index in kept:
            continue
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


#: 短于这个长度的文本分段算「次要短段」（顺手的备注，值得多留一会儿）；
#: 长于此的是载荷（附件正文），削减量优先由它们承担。
#: 与 pipeline 请求摘要每段留 8000 字符的口径一致。
_SHORT_PART_CHARS = 8000

#: 被压缩过的正文都带这个尾巴，模型和用户都能看出这里被裁过。
_TRUNCATED_MARK = "…（内容已被压缩截断）"

#: 压缩 checkpoint 与任务目标的 vendor 标记：这两类条目**不准被截断**。
#: 没有标记的历史 checkpoint 靠文本特征识别（老会话升级后照样保护）。
CHECKPOINT_KIND = "compaction_checkpoint"
OBJECTIVE_KIND = "objective"
CHECKPOINT_TAG = "<compacted-summary>"
CHECKPOINT_PREAMBLE_PREFIX = "This is an automatically generated checkpoint"

#: 工具结果兜底截断的标记。与 `tool_result_pruner` 的中间修剪用同一个标记：
#: 模型只需要知道「中段被削了」，不需要区分是谁削的。
TOOL_TRUNCATED_MARK = "\n\n[... tool result middle pruned ...]\n\n"

#: 工具结果兜底截断时保留的头尾字符数。
_TOOL_HEAD_CHARS = 2048
_TOOL_TAIL_CHARS = 512


def item_kind(item: Item) -> str | None:
    """条目在压缩语义里的角色标记（没有标记返回 None）。"""
    kind = (item.vendor or {}).get("portico.kind")
    return kind if isinstance(kind, str) else None


def is_checkpoint_item(item: Item) -> bool:
    """是不是压缩 checkpoint（含没有 vendor 标记的历史 checkpoint）。"""
    if item_kind(item) == CHECKPOINT_KIND:
        return True
    if item.type != "message" or item.role != "user":
        return False
    text = item.text()
    return CHECKPOINT_TAG in text or text.startswith(CHECKPOINT_PREAMBLE_PREFIX)


def is_objective_item(item: Item) -> bool:
    """是不是被标记为任务目标的用户消息。"""
    return item_kind(item) == OBJECTIVE_KIND


def tag_item(item: Item, kind: str) -> Item:
    """返回带 vendor 标记的副本（不改原对象：历史条目可能被多处共享）。"""
    vendor = dict(item.vendor or {})
    vendor["portico.kind"] = kind
    return item.model_copy(update={"vendor": vendor})


def shrink_tool_result(item: Item, need_tokens: int) -> Item | None:
    """把一条工具结果压到 `need_tokens` 以内：保留头尾，中间按预算削。

    与 `tool_result_pruner` 的区别：pruner 按固定阈值做一次中间修剪；这里是
    兜底路径，要按剩余预算连续削。只改文本，不动 `call_id`，配对语义不变。
    返回新条目；已经够小或没有可削文本时返回 None。
    """
    if item.type != "function_call_output":
        return None
    text = item.text()
    cost = estimate_item_tokens(item)
    if not text or cost <= need_tokens:
        return None
    ratio = max(0.0, min(1.0, need_tokens / cost))
    target_chars = max(len(TOOL_TRUNCATED_MARK) + 2, int(len(text) * ratio))
    if target_chars >= len(text):
        return None
    # 头尾也要跟着预算缩：小窗口下固定留 2.5K 字符会削不进预算。
    head_len = min(_TOOL_HEAD_CHARS, max(1, target_chars // 2))
    tail_len = min(_TOOL_TAIL_CHARS, max(0, target_chars // 4))
    if len(text) <= head_len + tail_len:
        return None
    head = text[:head_len]
    tail = text[-tail_len:] if tail_len > 0 else ""
    middle_budget = max(
        0, target_chars - len(head) - len(tail) - len(TOOL_TRUNCATED_MARK)
    )
    middle = text[head_len : len(text) - tail_len if tail_len > 0 else len(text)][
        :middle_budget
    ]
    new_text = f"{head}{middle}{TOOL_TRUNCATED_MARK}{tail}"
    new_item = item.model_copy(deep=True)
    placed = False
    new_parts: list[ContentPart] = []
    for part in new_item.content:
        if part.type == "text" and part.text:
            new_parts.append(part.model_copy(update={"text": "" if placed else new_text}))
            placed = True
        else:
            new_parts.append(part)
    new_item.content = new_parts
    return new_item


def _text_indexes(item: Item) -> list[int]:
    """一条消息里带正文的分段下标。"""
    return [
        index
        for index, part in enumerate(item.content)
        if part.type == "text" and part.text
    ]


def split_message_tiers(item: Item) -> tuple[list[int], list[int], list[int]]:
    """把一条消息的正文分段分成三层。

    - **主锚点**：第一个文本分段。api.v1 里用户手打的指令永远排在附件前面，
      它是「这条消息要干什么」，最该活下来；
    - **次要短段**：其余不超过 `_SHORT_PART_CHARS` 的分段（顺手的备注也值得留）；
    - **载荷**：其余的大段正文，通常是附件展开出来的材料——削减量由它们承担。

    线上踩过的坑：一条用户消息 = 20 字指令 + 20 份 HTML 时，按「整条一个
    比例」截断会把指令砍到只剩 3 个字，而几百 KB 的材料只砍掉 15%——
    保留下来的全是材料，丢掉的恰好是任务本身。
    """
    indexes = _text_indexes(item)
    if not indexes:
        return [], [], []
    primary = [indexes[0]]
    secondary: list[int] = []
    payload: list[int] = []
    for index in indexes[1:]:
        text = item.content[index].text or ""
        if len(text) <= _SHORT_PART_CHARS:
            secondary.append(index)
        else:
            payload.append(index)
    return primary, secondary, payload


def _cut_tier(
    item: Item,
    tier: list[int],
    source: dict[int, str],
    need_tokens: int,
) -> None:
    """按比例削掉这一层，直到总量进预算（或这一层被清空）。

    保留长度**单调递减**：每次都按上一次的长度再乘一个比例，而不是回到原文
    重切（那样每轮都会把内容撑回去，在「刚好差一点」的预算上反复震荡）。
    每次都从原始文本切，所以不会把上一轮的截断标记叠进去。
    """
    kept = {index: len(source[index]) for index in tier}
    for _ in range(6):
        cost = estimate_item_tokens(item)
        excess = cost - need_tokens
        if excess <= 0:
            return
        tier_cost = sum(estimate_part_tokens(item.content[index]) for index in tier)
        if tier_cost <= 0:
            return
        ratio = max(0.0, 1.0 - excess / tier_cost)
        for index in tier:
            new_len = int(kept[index] * ratio)
            text = source[index][:new_len]
            item.content[index].text = (
                text + _TRUNCATED_MARK if new_len < len(source[index]) else text
            )
            kept[index] = new_len


def shrink_message(item: Item, need_tokens: int) -> tuple[Item, int] | None:
    """把一条消息压到 `need_tokens` 以内：先砍载荷，锚点留到最后。

    分层顺序是「载荷 → 次要短段 → 主锚点」：任务指令只有在别的都削光
    还装不下时才会被动，且按比例削（长任务描述不会被一刀切掉）。

    返回 `(压过的新消息, 实际减掉的 token 数)`；没法压时返回 None。
    """
    primary, secondary, payload = split_message_tiers(item)
    if not (primary or secondary or payload):
        return None
    new_item = item.model_copy(deep=True)
    source = {
        index: new_item.content[index].text or ""
        for index in (*primary, *secondary, *payload)
    }
    before = estimate_item_tokens(new_item)
    for tier in (payload, secondary, primary):
        if estimate_item_tokens(new_item) <= need_tokens:
            break
        if tier:
            _cut_tier(new_item, tier, source, need_tokens)
    after = estimate_item_tokens(new_item)
    return new_item, before - after


def truncate_oversized_items(
    items: list[Item],
    *,
    budget: int,
    keep_tail_items: int,
    protected_indexes: set[int] | None = None,
    immutable_indexes: set[int] | None = None,
) -> tuple[list[Item], list[dict[str, Any]]]:
    """保底内容本身就超预算时，先削工具结果，再截断最长消息的正文。

    单条消息可能比整个窗口还大（用户贴了一大段、工具返回了巨量输出）。
    这时再怎么丢历史也装不下，只能把那条消息的正文截短——对应 dsh 的
    `compaction-tool-result-pruner`。

    削减顺序（线上教训：只削 message 时，超额会全部落到压缩 checkpoint 和
    用户任务上，把任务目标截成 42 个字）：

    1. **工具结果**：token 大头，中间截断、保留头尾与 `call_id`；
    2. **普通消息**：分层截断（载荷 → 次要短段 → 主锚点）；
    3. **保护区消息**：别的都削完还装不下时才动。

    `immutable_indexes`（压缩 checkpoint）**任何情况下都不动**：真要装不下，
    宁可不压，也不能把摘要（任务目标的唯一载体之一）截坏；用户指令走保护区，
    按分层规则最后削，指令分段不会被整段砍掉。

    返回 `(裁剪后的条目, 截断留痕)`。留痕说明哪条被截了多少。
    """
    if not items:
        return items, []
    immutable = set(immutable_indexes or ())
    costs = [estimate_item_tokens(item) for item in items]
    total = sum(costs)
    if total <= budget:
        return items, []

    result = list(items)
    truncated: list[dict[str, Any]] = []

    # 1) 工具结果先削：它们是 token 大头，而且截正文不破坏调用配对。
    tail_from = max(0, len(items) - keep_tail_items)
    tool_order = sorted(
        (
            index
            for index in range(len(items))
            if costs[index] > 0
            and index not in immutable
            and result[index].type == "function_call_output"
        ),
        key=lambda index: (index >= tail_from, -costs[index]),
    )
    for index in tool_order:
        over = total - budget
        if over <= 0:
            break
        current = estimate_item_tokens(result[index])
        if current <= 0:
            continue
        shrunk = shrink_tool_result(result[index], max(0, current - over))
        if shrunk is None:
            continue
        saved = current - estimate_item_tokens(shrunk)
        if saved <= 0:
            continue
        result[index] = shrunk
        costs[index] = current - saved
        total -= saved
        truncated.append(
            {
                "action": "truncate_tool_result",
                "index": index,
                "type": shrunk.type,
                "role": shrunk.role,
                "name": shrunk.name,
                "call_id": shrunk.call_id,
                "chars_before": len(items[index].text()),
                "chars_after": len(shrunk.text()),
                "estimated_tokens_before": current,
                "estimated_tokens_after": estimate_item_tokens(shrunk),
            }
        )

    # 2) 消息：非保护区先削、保护区最后；immutable 永不碰。
    protected = (protected_indexes or set()) - immutable
    candidates = [
        (index, costs[index])
        for index in range(len(items))
        if costs[index] > 0 and index not in protected and index not in immutable
    ]
    reserve = [
        (index, costs[index])
        for index in range(len(items))
        if costs[index] > 0 and index in protected
    ]

    # 先截旧的、再截长的：越久远的内容越该让位给用户刚说的话。
    protected_from = max(0, len(items) - keep_tail_items)
    ordered = sorted(candidates, key=lambda pair: (pair[0] >= protected_from, -pair[1]))
    ordered.extend(sorted(reserve, key=lambda pair: (pair[0] >= protected_from, -pair[1])))
    for index, _cost in ordered:
        if index in immutable:
            continue
        over = total - budget
        if over <= 0:
            break
        item = result[index]
        # 工具调用/结果不在这里处理（上面已经按正文截过；function_call 没有正文）。
        if item.type != "message":
            continue
        current = estimate_item_tokens(item)
        if current <= 0:
            continue
        target = max(0, current - over)
        shrunk = shrink_message(item, target)
        if shrunk is None:
            continue
        new_item, saved = shrunk
        if saved <= 0:
            continue
        result[index] = new_item
        total -= saved
        truncated.append(
            {
                "action": "truncate",
                "index": index,
                "type": item.type,
                "role": item.role,
                "chars_before": len(item.text()),
                "chars_after": len(new_item.text()),
                "estimated_tokens_before": current,
                "estimated_tokens_after": estimate_item_tokens(new_item),
            }
        )
    return result, truncated

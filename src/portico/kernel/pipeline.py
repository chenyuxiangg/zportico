"""请求管线：把一次模型调用拆成钩子与能力之间的固定步骤。

on_request → on_llm_pre → on_route → 适配器调用 → on_stream_event → on_llm_post
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import itertools
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .compaction import COMPACTOR_CAPABILITY, CompactionResult, CompactionTrigger
from .errors import (
    CapabilityNotFound,
    Conflict,
    DegenerateOutput,
    GatewayError,
    InvalidRequest,
    NoCandidate,
    ToolCallMarkup,
    ToolSetInconsistent,
    UpstreamError,
)
from .graph.capabilities import GRAPH_CONTROLLER_CAPABILITY
from .hooks import DROP
from .model_caps import capability_from_caps, effort_error
from .text_quality import FILLER_PLACEHOLDER, degenerate_output, filler_loop
from .tool_markup import (
    REDACTED,
    find_tool_markup,
    parse_dsml_calls,
    redact_tool_markup,
    strip_markup_placeholder,
    strip_markup_residue,
)
from .tooling import TOOL_RUNTIME_CAPABILITY, ToolCall, pending_calls, tool_result_item
from .types import (
    CanonicalRequest,
    CanonicalResponse,
    ContentPart,
    Deployment,
    InboxClaim,
    Item,
    RequestContext,
    StreamEvent,
    Usage,
)

# 单条消息在请求摘要里最多留多少字符；超了截断并标记。
_MAX_ITEM_TEXT = 8000

#: 子 Agent（delegated child）没有人工确认入口：需要审批的工具调用直接拒绝。
DELEGATION_DENIED_REASON = (
    "子 Agent 的权限范围在派发时固定，需要人工审批的操作已被自动拒绝。"
    "不要重试这个操作；把限制写进最终回复，交给主 Agent 处理。"
)


def _item_has_content(item: Item) -> bool:
    """插话条目是不是真的有内容（正文或附件）；空条目不该占一次模型请求。"""
    if item.type != "message":
        return True
    if item.text().strip():
        return True
    return any(part.type != "text" or part.url or part.data for part in item.content)


def summarize_item(item: Item) -> dict[str, Any]:
    """一条消息的摘要：模型这一轮实际收到的内容。"""
    parts: list[dict[str, Any]] = []
    for part in item.content:
        text = part.text or ""
        truncated = len(text) > _MAX_ITEM_TEXT
        parts.append(
            {
                "type": part.type,
                "chars": len(text),
                "text": text[:_MAX_ITEM_TEXT],
                "truncated": truncated,
                "mime_type": part.mime_type,
            }
        )
    return {
        "type": item.type,
        "role": item.role,
        "name": item.name,
        "call_id": item.call_id,
        "parts": parts,
    }


def summarize_request(
    req: CanonicalRequest, *, requested_model: str | None = None
) -> dict[str, Any]:
    """请求摘要：模型这一轮实际收到的东西。

    记的是「模型看到了什么」：系统块、工具定义、路由结果、以及每条消息的内容。
    on_llm_pre 钩子注入的东西也在里面，所以上下文注入是可审计的。
    requested_model 是客户端要的别名，model 是路由之后真正用的部署。

    请求级凭证只留厂商名（`credential_providers`），值不进事件流：
    摘要会被写进会话库、回放接口和界面，密钥进去就等于公开。
    """
    return {
        "requested_model": requested_model,
        "model": req.model,
        "deployment": req.deployment.model_dump(mode="json") if req.deployment else None,
        "deployment_override": (
            req.deployment_override.model_dump(mode="json") if req.deployment_override else None
        ),
        "credential_providers": sorted(req.credentials),
        "timeout_s": req.timeout_s,
        "request_vendor": req.request_vendor,
        "system_blocks": [block.model_dump(mode="json") for block in req.system_blocks],
        "tools": [
            {
                "name": tool.name,
                "description": tool.description,
                "requires_approval": tool.requires_approval,
                "parameters": tool.parameters,
            }
            for tool in req.tools
        ],
        "items": [summarize_item(item) for item in req.items],
        "params": req.params.model_dump(mode="json"),
        "required_caps": sorted(req.required_caps),
        "metadata": req.metadata,
    }


class ConcurrencyGate:
    """全局并发槽（超出排队）+ 同一会话只允许一个生成。"""

    def __init__(self, limit: int) -> None:
        self._sem = asyncio.Semaphore(max(1, limit))
        self._locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def slot(self, conversation_id: str | None) -> AsyncIterator[None]:
        lock = self._locks.setdefault(conversation_id, asyncio.Lock()) if conversation_id else None
        if lock is not None and lock.locked():
            raise Conflict("同一会话同时只允许一个生成")
        async with self._sem:
            if lock is None:
                yield
                return
            await lock.acquire()
            try:
                yield
            finally:
                lock.release()


@dataclass
class _RunState:
    texts: dict[int, list[str]] = field(default_factory=dict)
    reasonings: dict[int, list[str]] = field(default_factory=dict)
    tool_calls: dict[str, dict[str, Any]] = field(default_factory=dict)
    usage: Usage = field(default_factory=Usage)
    finish_reason: str | None = None
    ttft_ms: int | None = None

    def absorb(self, ev: StreamEvent) -> None:
        if ev.type == "text.delta":
            self.texts.setdefault(ev.index, []).append(ev.text or "")
        elif ev.type == "reasoning.delta":
            self.reasonings.setdefault(ev.index, []).append(ev.text or "")
        elif ev.type in ("tool_call.delta", "tool_call.done"):
            key = ev.call_id or ev.name or str(len(self.tool_calls))
            call = self.tool_calls.setdefault(
                key, {"name": ev.name, "arguments": None, "buffer": []}
            )
            if ev.name:
                call["name"] = ev.name
            if ev.type == "tool_call.delta" and ev.text:
                call["buffer"].append(ev.text)
            if ev.type == "tool_call.done":
                call["arguments"] = ev.arguments
        elif ev.type == "usage" and ev.usage is not None:
            self.usage = ev.usage
        elif ev.type == "end":
            self.finish_reason = ev.finish_reason

    def items(self) -> list[Item]:
        items: list[Item] = []
        for index in sorted(self.reasonings):
            text = "".join(self.reasonings[index])
            if text:
                items.append(Item(type="reasoning", content=[ContentPart(type="text", text=text)]))
        for index in sorted(self.texts):
            text = "".join(self.texts[index])
            if text:
                items.append(
                    Item(
                        type="message",
                        role="assistant",
                        content=[ContentPart(type="text", text=text)],
                    )
                )
        for call_id, call in self.tool_calls.items():
            args = call.get("arguments")
            if args is None and call.get("buffer"):
                raw = "".join(call["buffer"])
                try:
                    args = json.loads(raw)
                except json.JSONDecodeError:
                    args = {"_raw": raw}
            items.append(
                Item(
                    type="function_call",
                    call_id=call_id,
                    name=call.get("name"),
                    arguments=args or {},
                )
            )
        return items

    def reset(self) -> None:
        """清空已吸收的内容（溢出重试前用：上一轮的内容不算数）。"""
        self.texts.clear()
        self.reasonings.clear()
        self.tool_calls.clear()
        self.usage = Usage()
        self.finish_reason = None

    def clear_content(self) -> None:
        """只清内容、保留用量与首字节耗时（工具循环进入下一轮模型回合前用）。"""
        self.texts.clear()
        self.reasonings.clear()
        self.tool_calls.clear()


@dataclass
class _Turn:
    """一次请求里「模型回合 → 工具回合」循环的累积产出。"""

    #: 本次请求新产出的条目，按发生顺序（助手正文、工具调用、工具结果）。
    items: list[Item] = field(default_factory=list)
    #: 各轮上游用量之和。
    usage: Usage = field(default_factory=Usage)
    #: 有工具调用在等人工确认。
    suspended: bool = False
    #: 已经跑了几轮模型回合。
    rounds: int = 0
    #: 是否因为单轮预算用完而暂停（等用户决定怎么继续）。
    budget_paused: bool = False
    #: 本 turn 里已经做过的压缩；后续轮次复用它，保持 prompt 前缀稳定。
    compaction: CompactionResult | None = None
    #: 连续相同工具调用的状态（DSH 风格提醒用）。
    repeat_key: str | None = None
    repeat_count: int = 0
    #: 最后一轮真正发给模型的请求（压缩之后）。
    bound: CanonicalRequest | None = None
    #: 本 turn 成功写过的文件（收尾提醒与进度展示用）。
    written_files: set[str] = field(default_factory=set)
    #: 本 turn 成功新建的文件数。
    created_files: int = 0
    #: 本 turn 累计工具调用数（进度展示用）。
    tool_calls: int = 0
    #: 上一轮厂商回报的输入 token（真实 prompt 大小，给下一轮压缩校准用）。
    last_input_tokens: int = 0
    #: 为「只回计划、不调工具」追加过几次催促。
    dangling_nudges: int = 0
    #: 连续多少轮「没有新信息、没有改文件、也没有正文」（原地打转判定用）。
    no_progress_rounds: int = 0
    #: 原地打转的催办是否已经发过（每 turn 最多一次）。
    no_progress_nudged: bool = False
    #: 本轮见过的「取证指纹」→ 首次出现在第几轮（判断是不是又读了一遍）。
    evidence_seen: dict[str, int] = field(default_factory=dict)
    #: 每个文件已经被读过的行区间：（起点, 终点, 首次出现的轮号）。
    read_coverage: dict[str, list[tuple[int, int, int]]] = field(default_factory=dict)
    #: 最近一次压缩完成时已经跑完的轮数（压缩后重读不算重复）。
    last_compaction_round: int = 0
    #: 本 turn 里压缩了多少次（压缩抖动看这条）。
    compactions: int = 0
    #: 连续多少轮没有可见正文（静默长跑提醒用）。
    silent_rounds: int = 0
    #: 静默提醒 / 抖动提醒是否已经发过（各级每 turn 只发一次）。
    silent_nudged: bool = False
    thrash_nudged: bool = False
    #: 为「快到单轮轮次上限」提醒过没有（每 turn 一次）。
    round_nudged: bool = False
    #: 最近一轮被判成「重复」的取证目标：（指纹, 首次出现的轮号），账单里点名用。
    last_repeats: list[tuple[str, int]] = field(default_factory=list)
    #: 为「todo 里有做完没勾的项」提醒过没有（每轮最多一次）。
    todo_reminded: bool = False
    #: 这一轮是不是以「悬空计划」收尾（正文停在「：」后面、没有任何工具调用）。
    suspicious_end: bool = False
    #: 为「标记写调用」重试过几次（上限见 agent.markup_retry_limit）。
    markup_retries: int = 0
    #: 本 turn 里助手正文退化成「动作复读」的次数（filler_loop 命中）。
    filler_rounds: int = 0
    #: 为「退化正文」注入过几次提醒（上限见 agent.filler_nudge_limit）。
    filler_nudged: int = 0
    #: 下一轮是否要追加一条「退化正文」提醒（工具结果之后再追加，避免打断配对）。
    filler_nudge_pending: bool = False
    #: 本 turn 是否已经因 filler≥2 记录过 T4 退化（只记一次）。
    filler_degraded: bool = False
    #: 已领取、尚未落定的插话领取号：下一步开始时落定，轮次提前结束时放回。
    pending_claim: str | None = None


@dataclass
class _ToolPhase:
    """一轮工具处理的产出。"""

    suspended: bool = False
    outputs: list[Item] = field(default_factory=list)
    #: 这一轮网关完全不接管（存在没注册的工具）：调用只转发给客户端。
    passthrough: bool = False
    #: 这一轮成功写过的文件（相对路径）。
    touched_files: set[str] = field(default_factory=set)
    #: 新建文件数。
    created_files: int = 0


#: DSH 风格的重复工具调用提醒阈值（仅提醒，不阻断）。
_REPEAT_REMINDER_THRESHOLDS = (3, 5, 8)

#: 改动会话状态、算「有进展」的工具（正文与文件改动另算；见 _stall_nudge）。
_PROGRESS_TOOLS = frozenset({"todo_write", "create_goal", "update_goal", "ask_user", "present"})

#: 取证指纹的长度上限：只用来判断「是不是同一处」，不需要可变部分的全文。
_EVIDENCE_MAX_CHARS = 200


def _tool_call_key(call: ToolCall) -> str:
    return json.dumps([call.name, call.arguments], sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _squash(value: object) -> str:
    """把参数压成一行短文本：空白折叠、截断到固定长度。"""
    return " ".join(str(value or "").split())[:_EVIDENCE_MAX_CHARS]


def _evidence_key(call: ToolCall) -> str:
    """一次工具调用的「取证指纹」（参数归一化后的身份）。

    光有指纹还判不了重复（同样的命令可能读到新内容），`_record_evidence` 会再拼上
    返回内容摘要，两者都相同才算「同一份内容又取了一遍」。只覆盖「取信息」的工具；
    写文件、动 todo 这些由调用方单独算作进展。
    """
    args = call.arguments if isinstance(call.arguments, dict) else {}
    name = (call.name or "").strip()
    if name == "read":
        path = _squash(args.get("path") or args.get("file_path"))
        return f"read:{path}:{args.get('offset')}:{args.get('limit')}"
    if name in ("bash", "shell"):
        return "bash:" + _squash(args.get("command"))
    if name in ("grep", "glob", "list", "find"):
        target = _squash(args.get("pattern") or args.get("query") or args.get("glob"))
        return f"{name}:{target}@{_squash(args.get('path') or '')}"
    if name in ("web_search", "web_fetch"):
        return f"{name}:{_squash(args.get('query') or args.get('url'))}"
    return f"{name}:{_squash(json.dumps(args, sort_keys=True, ensure_ascii=False))}"


def _evidence_digest(text: str) -> str:
    """把「这一次实际读回来的内容」压成一个短摘要。

    指纹只认参数，没法区分「同样的命令、文件已经变了」；带上结果摘要之后，
    「同一次调用 + 同一份返回」才算重复，内容变了就是新信息。
    """
    return hashlib.blake2b(text.encode("utf-8", "replace"), digest_size=8).hexdigest()


def _read_span(call: ToolCall) -> tuple[str, int, int] | None:
    """`read` 的行区间（起点, 终点）；整读或参数缺失时返回 None。"""
    if call.name != "read":
        return None
    args = call.arguments if isinstance(call.arguments, dict) else {}
    path = str(args.get("path") or args.get("file_path") or "").strip()
    if not path:
        return None
    try:
        start = max(0, int(args.get("offset") or 0))
        limit = int(args.get("limit") or 0)
    except (TypeError, ValueError):
        return None
    if limit <= 0:
        return None
    return path, start, start + limit


def _covered_round(
    spans: list[tuple[int, int, int]], start: int, end: int
) -> int | None:
    """这段区间是否已经被读过：被覆盖就返回最早那次读它的轮号。"""
    cursor, earliest = start, None
    for begin, finish, round_no in sorted(spans):
        if finish <= cursor:
            continue
        if begin > cursor:
            return None
        if earliest is None or round_no < earliest:
            earliest = round_no
        cursor = max(cursor, finish)
        if cursor >= end:
            return earliest
    return None


def _evidence_label(key: str) -> str:
    """把指纹变成账单里能读懂的一句话。"""
    label = key.replace(":", " ", 1)
    return label if len(label) <= 120 else label[:117] + "…"


#: 「悬空计划」的句尾：模型写完「接下来/现在…」的预告就停了，工具调用没发出来。
_DANGLING_TAILS = ("：", ":")
#: 只认短句：真正的长回答偶尔以冒号结尾（列表引导句），不该被误判成退化。
_DANGLING_MAX_CHARS = 300


def _looks_like_dangling_plan(text: str) -> bool:
    """这一轮是不是「只回了计划、没调工具」。

    线上真实退化：flash 类模型在长上下文里会输出
    「0.1.108 未被占用。版本一致性用例先跑一遍，再提交：」然后直接结束，
    一个 tool_call 都没有发；内核以前把这种收尾当成本轮正常完成。
    """
    stripped = (text or "").rstrip()
    if not stripped or len(stripped) > _DANGLING_MAX_CHARS:
        return False
    return stripped.endswith(_DANGLING_TAILS)


def _markup_retry_nudge(marker: str) -> Item:
    """纠正一次：别再输出标记，直接调用工具。

    提示里**不复述标记原文**——线上已经出现过「上下文里有标记、下一轮照着写」
    的传染，纠正文案只描述事实，不给可模仿的样例。
    """
    return Item(
        type="message",
        role="system",
        content=[
            ContentPart(
                type="text",
                text=(
                    f"[格式纠正] 你上一条回复把工具调用写成了文本（识别为 {marker}），"
                    "这一轮没有任何结构化工具调用，那段文字不会被执行，已从上下文里"
                    "替换成占位。不要用文字描述或示例代替调用：直接调用工具（需要 bash "
                    "就调用 bash），把参数放进调用里，把下一步真的做完；如果确实已经"
                    "做完，请给出明确结论，不要留下悬空的句子。"
                ),
            )
        ],
    )


#: 折叠占位条目的标记：`vendor.portico.kind` 等于它的助手消息只给人看，
#: 组装下一次请求 / 回放历史时会被剔除，不再回灌模型（模型会照抄占位）。
FILLER_COLLAPSED_KIND = "filler_collapsed"


def _filler_nudge() -> Item:
    """退化正文提醒：要求直接发调用或给结论，不要复述动作。

    这条提醒放在**工具结果之后**（下一轮请求尾部），不动本轮已经发出去的字。
    """
    return Item(
        type="message",
        role="system",
        content=[
            ContentPart(
                type="text",
                text=(
                    "[退化提醒] 你上一轮的正文在反复复述「调用/执行/好」这类动作词，"
                    "没有给出任何新信息，这段正文已从上下文里折叠掉。"
                    "直接发出需要的工具调用；如果已经做完，给明确结论。"
                    "不要再描述「我现在要调用什么」。"
                ),
            )
        ],
    )


def _collapse_filler_text(items: list[Item]) -> list[Item]:
    """把本轮助手正文换成占位，保留工具调用与其它条目。

    工具调用必须原样留着：这一轮是**合法**的执行，只是正文退化了。

    正文落库为空，只打 `portico.kind=filler_collapsed` 标记：占位文案由前端
    渲染，历史里不再出现可被模型照抄的句子（线上 sess_af504f650fd04a21 15:10
    起一条消息 133 次占位符）。`_for_model` 仍按标记剔除，旧库里的占位文本
    也由读侧过滤。
    """
    collapsed: list[Item] = []
    for item in items:
        if item.type == "message" and item.role == "assistant":
            collapsed.append(
                item.model_copy(
                    update={
                        "content": [],
                        "vendor": {
                            **(item.vendor or {}),
                            "portico.kind": FILLER_COLLAPSED_KIND,
                        },
                    }
                )
            )
        else:
            collapsed.append(item)
    return collapsed


def _for_model(items: list[Item]) -> list[Item]:
    """拼下一次请求时剔掉「只给人看」的条目（折叠占位）。"""
    return [
        item
        for item in items
        if (item.vendor or {}).get("portico.kind") != FILLER_COLLAPSED_KIND
    ]


def _strip_markup_residue(
    round_items: list[Item], assistant_text: str
) -> tuple[list[Item], str, int]:
    """剥掉助手正文末尾的裸闭合标签残片，返回（新条目、新正文、剥掉的字数）。

    厂商把模型原生的 DSML 块解析成结构化 tool_call 之后，常把闭合标签留在正文
    里（`…先验证：</parameter>`）。它不带 DSML 字样，`find_tool_markup` 认不出，
    原样入库就是下一轮的坏范例：线上 sess_af504f650fd04a21 一轮 14 条残片里
    12 条是这种，模型照着写、最后整轮被判死（两小时没有新事件）。同时删掉
    「已丢弃」占位——模型会把那句话当新标记照抄（同一会话 20:54 那一轮）。
    """
    cleaned: list[Item] = []
    removed = 0
    for item in round_items:
        if item.type != "message" or item.role != "assistant" or not item.content:
            cleaned.append(item)
            continue
        parts: list[ContentPart] = []
        for part in item.content:
            if part.type == "text" and part.text:
                # 两件事一起做：剥末尾的裸闭合标签残片，删掉我们自己插过的
                # 「已丢弃」占位（模型会照抄这句，等于换个形态继续污染）。
                text = strip_markup_placeholder(strip_markup_residue(part.text))
                removed += len(part.text) - len(text)
                parts.append(part.model_copy(update={"text": text}))
            else:
                parts.append(part)
        cleaned.append(item.model_copy(update={"content": parts}))
    if not removed:
        return round_items, assistant_text, 0
    text = "".join(
        part.text or ""
        for item in cleaned
        if item.type == "message" and item.role == "assistant"
        for part in item.content
    )
    return cleaned, text, removed


def _repeat_reminders(turn: _Turn, calls: list[ToolCall]) -> list[str]:
    """按“连续相同工具+参数”计数，返回本轮要注入下一请求的提醒文本。"""
    notes: list[str] = []
    for call in calls:
        key = _tool_call_key(call)
        if key == turn.repeat_key:
            turn.repeat_count += 1
        else:
            turn.repeat_key = key
            turn.repeat_count = 1
        if turn.repeat_count in _REPEAT_REMINDER_THRESHOLDS:
            notes.append(
                f"[工具调用提醒] 你已经连续第 {turn.repeat_count} 次以相同参数调用工具 {call.name}。"
                "请先检查上一次结果；如果信息已经足够，直接给出结论，不要重复调用；否则换一种方法。"
            )
    return notes


def _merge_usage(total: Usage, delta: Usage) -> Usage:
    """把一轮的用量并进总数（工具循环里每一轮都是一次独立的上游调用）。"""
    return Usage(
        input_tokens=total.input_tokens + delta.input_tokens,
        output_tokens=total.output_tokens + delta.output_tokens,
        reasoning_tokens=total.reasoning_tokens + delta.reasoning_tokens,
        cached_tokens=total.cached_tokens + delta.cached_tokens,
        cache_write_tokens=total.cache_write_tokens + delta.cache_write_tokens,
        cache_write_5m_tokens=total.cache_write_5m_tokens + delta.cache_write_5m_tokens,
        cache_write_1h_tokens=total.cache_write_1h_tokens + delta.cache_write_1h_tokens,
        source=delta.source or total.source,
        cost_usd=(
            (total.cost_usd or 0.0) + (delta.cost_usd or 0.0)
            if total.cost_usd is not None or delta.cost_usd is not None
            else None
        ),
        price_version=delta.price_version or total.price_version,
        injected_memory_tokens=total.injected_memory_tokens + delta.injected_memory_tokens,
        injected_kb_tokens=total.injected_kb_tokens + delta.injected_kb_tokens,
    )


def _append_items(req: CanonicalRequest, extra: list[Item]) -> CanonicalRequest:
    """在请求末尾追加条目，返回新请求（原对象不动：它可能已经被交给厂商）。"""
    return req.model_copy(update={"items": [*req.items, *extra]})


class ChatPipeline:
    #: 上游报上下文溢出时最多重试几次（每次压缩得更狠）。
    _OVERFLOW_MAX_ATTEMPTS = 3

    def __init__(self, kernel: Any) -> None:
        self._k = kernel

    # ---------- 路由与适配器选择 ----------

    @staticmethod
    def _caps_ok(deployment: Deployment, required: set[str]) -> bool:
        if not required or deployment.caps is None:
            return True  # 未声明能力时不过滤；能力探测在后续里程碑补齐
        return all(deployment.caps.supports(cap) is not False for cap in required)

    @staticmethod
    def _check_reasoning_effort(req: CanonicalRequest, deployment: Deployment) -> None:
        """档位必须是被选中的部署支持的；不支持就明确报错，不静默降级。

        静默降级最坏：用户以为自己跑在高强度档位上，厂商那边其实把参数
        忽略了（LiteLLM 的厂商白名单就会干这事），钱照花、效果照旧。
        """
        effort = (req.params.reasoning_effort or "").strip()
        if not effort:
            return
        reason = effort_error(capability_from_caps(deployment.caps), effort)
        if reason:
            raise InvalidRequest(f"{deployment.key} 不支持思考档位「{effort}」：{reason}")

    def _check_tool_consistency(self, req: CanonicalRequest) -> None:
        """提示词里宣传的工具与 `req.tools` 必须同源。

        「提示词说有这个工具、请求里没有」是最危险的一种不一致：模型会以为
        自己能调工具，于是把调用写成文本标记（线上真实案例：收件箱派发的一轮
        没带工具定义，DeepSeek 吐了一整段 `<｜｜DSML｜｜ calls>`，这一轮还报了
        completed）。这种请求一律不发，直接失败——静默降级比报错坏得多。

        宣传来源有两类：`tool:*` 块（块名就是工具名）和散文块（行为准则、技能
        目录——它们在正文里点名要求模型用某个工具，块名看不出来）。后者由块自己
        用 `SystemBlock.advertises` 声明；没声明就当它没宣传（宁可少查，不误报）。

        反方向（请求有工具、提示词没有 per-tool 块）是常态：只有带专用 guidance
        的工具才生成 `tool:*` 段，其余工具以 `ToolDef.description` 为准，所以这条
        不再记告警。
        """
        advertised = {
            block.name[len("tool:") :]
            for block in req.system_blocks
            if block.name.startswith("tool:")
        }
        # `tool:generic` 不是某个工具的名字；保留这段兼容旧插件注册的通用块。
        advertised.discard("generic")
        for block in req.system_blocks:
            advertised.update(block.advertises or [])
        provided = {tool.name for tool in req.tools}
        missing = sorted(advertised - provided)
        if missing:
            raise ToolSetInconsistent(
                "提示词宣传了工具，请求里却没有："
                f"{', '.join(missing)}（请求共 {len(provided)} 个工具）。"
                "这种请求会让模型把工具调用写成文本标记，已拒绝发送。",
                details={"advertised": sorted(advertised), "provided": sorted(provided)},
            )

    @staticmethod
    def _tool_markup_in(round_items: list[Item]) -> str | None:
        """这一轮的助手正文里有没有把工具调用写成文本标记。"""
        for item in round_items:
            if item.type != "message" or item.role != "assistant":
                continue
            for part in item.content:
                if part.type != "text" or not part.text:
                    continue
                hit = find_tool_markup(part.text)
                if hit is not None:
                    return hit
        return None

    @staticmethod
    def _redact_markup(
        round_items: list[Item], *, note: str | None = REDACTED
    ) -> list[Item]:
        """把这一轮助手正文里的调用标记换成占位（其余条目原样保留）。

        坏范例不许进历史：线上 sess_2029c86c820842b0 就是 22:38 留下一段
        闭标签残片、22:49 模型照着写整段标记，最后整轮被作废。原文只进事件
        与日志，正文换成占位。调用其实已经执行过时传 `note=None`（静默删标记）：
        占位那句话本身也会被模型照抄成新的标记形态。
        """
        redacted: list[Item] = []
        for item in round_items:
            if item.type != "message" or item.role != "assistant" or not item.content:
                redacted.append(item)
                continue
            parts = [
                part.model_copy(
                    update={"text": redact_tool_markup(part.text or "", note=note)}
                )
                if part.type == "text" and part.text
                else part
                for part in item.content
            ]
            redacted.append(item.model_copy(update={"content": parts}))
        return redacted

    def _markup_retry_limit(self) -> int:
        """「标记写调用」每 turn 最多自动重试几次；0 = 直接判失败（旧行为）。"""
        agent = getattr(self._k.config, "agent", None)
        return max(0, int(getattr(agent, "markup_retry_limit", 1) or 0))

    def _markup_parse_enabled(self) -> bool:
        """完整标记块是否先尝试解析回真正的工具调用（默认开）。"""
        agent = getattr(self._k.config, "agent", None)
        return bool(getattr(agent, "markup_parse_recover", True))

    def _recover_markup_calls(
        self,
        text: str,
        bound: CanonicalRequest,
        round_items: list[Item],
    ) -> list[ToolCall]:
        """把正文里的**完整**标记块复原成真正的工具调用（保守，失败就返回空）。

        复原出来的调用与模型正常产出的 `function_call` 同形，后面照常走
        `_tool_phase`：审批、沙箱、工具白名单一条不少——这里只解决「这段文字
        到底是调用还是在讲调用」。
        """
        if not self._markup_parse_enabled():
            return []
        parsed = parse_dsml_calls(text, bound.tools)
        if not parsed:
            return []
        calls: list[ToolCall] = []
        for call in parsed:
            call_id = f"call_markup_{uuid.uuid4().hex[:16]}"
            round_items.append(
                Item(
                    type="function_call",
                    call_id=call_id,
                    name=call.name,
                    arguments=call.arguments,
                )
            )
            calls.append(ToolCall(call_id=call_id, name=call.name, arguments=call.arguments))
        return calls

    async def route(self, req: CanonicalRequest) -> Deployment:
        """公开路由：手动压缩等旁路需要与正常请求一致的部署选择。"""
        return await self._route(req)

    async def _route(self, req: CanonicalRequest) -> Deployment:
        override = req.deployment_override
        if override is not None:
            # 请求级配置：这一轮就用它，不查注册表（别名、默认路由都不参与）。
            candidates = [override]
        else:
            candidates = [
                d
                for d in self._k.registry.resolve(req.model)
                if self._caps_ok(d, req.required_caps)
            ]
        if not candidates:
            raise NoCandidate(
                f"没有满足要求的模型部署：{req.model or '默认'}（所需能力：{sorted(req.required_caps)}）"
            )
        effort = (req.params.reasoning_effort or "").strip()
        if effort:
            # 档位也是路由条件：别名里排在前面的型号不支持这一档时，
            # 自动退到支持它的那个，而不是直接失败。
            usable = [
                d for d in candidates if not effort_error(capability_from_caps(d.caps), effort)
            ]
            if not usable:
                reasons = "；".join(
                    f"{d.key}：{effort_error(capability_from_caps(d.caps), effort)}"
                    for d in candidates
                )
                raise InvalidRequest(
                    f"没有支持思考档位「{effort}」的部署（{reasons}）"
                )
            candidates = usable
        chosen = await self._k.hooks.first_result("on_route", req=req, candidates=candidates)
        return chosen if isinstance(chosen, Deployment) else candidates[0]

    def _provider_for(self, deployment: Deployment) -> Any:
        if deployment.adapter:
            impl = self._k.capabilities.get_from(deployment.adapter, "llm_provider")
            if impl is None:
                raise CapabilityNotFound(f"部署指定的适配器 {deployment.adapter} 不可用")
            return impl
        return self._k.capabilities.require("llm_provider")

    # ---------- 上下文压缩 ----------

    async def _compact(
        self,
        req: CanonicalRequest,
        deployment: Deployment,
        *,
        trigger: CompactionTrigger,
        previous: CompactionResult | None = None,
        observed_tokens: int | None = None,
        degrade: bool = False,
    ) -> CompactionResult | None:
        """调用压缩能力；没装压缩插件时返回 None（请求原样发给模型）。

        压缩是可选能力：能力缺失、插件停用、或插件认为不需要压，都不动请求。

        `previous` 是同一个 turn 里上一次压缩的结果。插件据此决定「继续复用已有
        checkpoint」还是「再压一次」——每压一次都会改写 prompt 前缀，缓存全失效。

        `observed_tokens` 是上一轮厂商回报的输入 token（真实 prompt 大小）。
        字符估算对中文会低估 20%~40%，拿真实值校准才能让压力阈值说实话。
        """
        compactor = self._k.capabilities.get(COMPACTOR_CAPABILITY)
        if compactor is None:
            return None
        compact = compactor.compact
        try:
            params = inspect.signature(compact).parameters
        except (TypeError, ValueError):  # 签名拿不到就按旧接口调用
            params = {}
        kwargs: dict[str, Any] = {"deployment": deployment, "trigger": trigger}
        if "previous" in params:
            kwargs["previous"] = previous
        if "observed_tokens" in params and observed_tokens:
            kwargs["observed_tokens"] = int(observed_tokens)
        if "degrade" in params and degrade:
            kwargs["degrade"] = True
        # 压缩是一段可能失败的过程（摘要调用会打上游、可能被取消）。用一对
        # start/end 事件把它夹住：崩在中间时事件流里会留下一条没有 end 的 start，
        # 复盘能区分「压到一半」与「压完了」——这是 DSH 的事务语义里最便宜的一段。
        await self._k.events.publish(
            "context.compaction.start",
            {
                "request_id": req.id,
                "trace_id": req.trace_id,
                "conversation_id": req.conversation_id,
                "trigger": trigger,
                "previous": previous is not None,
            },
        )
        started = time.monotonic()
        # 兼容不认 previous / observed_tokens 的第三方压缩插件。
        try:
            result = await compact(req, **kwargs)
        except BaseException as exc:
            # 失败/取消也要落一条 end（status=failed），但不让它盖住原始异常。
            with contextlib.suppress(Exception):
                await self._publish_compaction_end(req, trigger, None, started, error=exc)
            raise
        if not isinstance(result, CompactionResult):
            result = None
        await self._publish_compaction_end(req, trigger, result, started)
        return result

    async def _publish_compaction_end(
        self,
        req: CanonicalRequest,
        trigger: CompactionTrigger,
        result: CompactionResult | None,
        started: float,
        *,
        error: BaseException | None = None,
    ) -> None:
        """压缩结束（或失败）留痕：只留判断「压了没、压了多久、压到多少」的字段。"""
        if error is not None:
            status = "failed"
        elif result is not None and result.compacted:
            status = "ok"
        else:
            status = "skipped"
        payload: dict[str, Any] = {
            "request_id": req.id,
            "trace_id": req.trace_id,
            "conversation_id": req.conversation_id,
            "trigger": trigger,
            "status": status,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
        if result is not None:
            payload.update(
                {
                    "compacted": result.compacted,
                    "dropped_count": len(result.dropped),
                    "kept_items": result.kept_items,
                    "estimated_tokens_before": result.estimated_tokens_before,
                    "estimated_tokens_after": result.estimated_tokens_after,
                    "context_window": result.context_window,
                }
            )
            # 校准诊断：skipped 的轮次也要能直接看到「这轮估高/估低了多少」。
            for key in (
                "calibration",
                "calibration_delta",
                "calibration_bias",
                "calibrated_tokens",
                "trigger_tokens",
                "forced_degrade",
            ):
                if key in result.layers:
                    payload[key] = result.layers[key]
        if error is not None:
            payload["error"] = f"{type(error).__name__}: {str(error)[:160]}"
        await self._k.events.publish("context.compaction.end", payload)

    # ---------- 单轮预算 ----------

    #: 预算暂停报告里列出的文件/最近动作上限（报告是给人看的，不追求全）。
    _BUDGET_MAX_FILES = 8
    _BUDGET_MAX_STEPS = 4
    #: 轮次提醒的触发比例：跑到上限的这个比例时先提醒一次「先落盘」。
    _ROUND_WARN_RATIO = 0.8
    _CURRENCY_SYMBOLS = {"USD": "$", "CNY": "¥", "EUR": "€"}

    def _turn_cost(self, turn: _Turn, deployment: Deployment) -> tuple[float | None, str]:
        """本 turn 的费用与币种：优先用已算好的，否则按 meter 的价目表现算。"""
        usage = turn.usage
        meter = self._k.capabilities.get("meter")
        currency = (getattr(meter, "currency", None) or "CNY") if meter is not None else "CNY"
        if usage.cost_usd is not None:
            return usage.cost_usd, usage.cost_currency or currency
        price = None
        price_for = getattr(meter, "price_for", None)
        if callable(price_for):
            # 选档要这次调用的用量（长度档）与时间（分时档）；2 参数的第三方 meter 也能用。
            try:
                price = price_for(deployment.provider, deployment.model, usage, datetime.now(UTC))
            except TypeError:
                price = price_for(deployment.provider, deployment.model)
        if price is None:
            return None, currency
        cached = min(usage.cached_tokens, usage.input_tokens)
        # 口径与 meter.sqlite 的 compute_cost 一致：推理 token 计入输出；
        # 缓存写入按 TTL 分档时各按自己的价算，没分档的余量仍走 cached_write。
        cost = (
            (usage.input_tokens - cached) * price.input
            + cached * price.cached_read
            + (usage.output_tokens + usage.reasoning_tokens) * price.output
        )
        write_5m = float(getattr(price, "cached_write_5m", 0.0) or 0.0)
        write_1h = float(getattr(price, "cached_write_1h", 0.0) or 0.0)
        if write_5m or write_1h:
            five = min(usage.cache_write_5m_tokens, usage.cache_write_tokens)
            hour = min(usage.cache_write_1h_tokens, usage.cache_write_tokens - five)
            rest = usage.cache_write_tokens - five - hour
            cost += five * write_5m + hour * write_1h + rest * price.cached_write
        else:
            cost += usage.cache_write_tokens * price.cached_write
        return cost / 1_000_000, currency

    def _money(self, value: float, currency: str) -> str:
        symbol = self._CURRENCY_SYMBOLS.get((currency or "CNY").upper(), "")
        return f"{symbol}{value:.2f}"

    @staticmethod
    def _brief(value: Any, limit: int = 60) -> str:
        text = str(value or "").replace("\n", " ").strip()
        return text if len(text) <= limit else text[: limit - 1] + "…"

    def _budget_files(self, turn: _Turn) -> list[str]:
        """本 turn 里写过的文件（只认 write/edit/present 的参数）。"""
        files: list[str] = []
        for item in turn.items:
            if item.type != "function_call" or item.name not in ("write", "edit", "present"):
                continue
            arguments = item.arguments or {}
            path = arguments.get("file_path") or arguments.get("path")
            if path and str(path) not in files:
                files.append(str(path))
            if len(files) >= self._BUDGET_MAX_FILES:
                break
        return files

    def _budget_steps(self, turn: _Turn) -> list[str]:
        steps: list[str] = []
        for item in reversed(turn.items):
            if item.type != "function_call":
                continue
            arguments = item.arguments or {}
            detail = (
                arguments.get("command")
                or arguments.get("file_path")
                or arguments.get("path")
                or arguments.get("pattern")
                or ""
            )
            steps.append(f"{item.name} `{self._brief(detail)}`")
            if len(steps) >= self._BUDGET_MAX_STEPS:
                break
        return list(reversed(steps))

    def _budget_gate(
        self,
        turn: _Turn,
        deployment: Deployment,
        req: CanonicalRequest,
        started: float,
    ) -> tuple[str, dict[str, Any]] | None:
        """单轮预算检查：超了返回（给人看的报告，给事件流的结构化数据）。"""
        agent = getattr(self._k.config, "agent", None)
        max_tokens = int(getattr(agent, "max_turn_input_tokens", 0) or 0)
        max_cost = float(getattr(agent, "max_turn_cost", 0.0) or 0.0)
        max_rounds = int(getattr(agent, "max_turn_rounds", 0) or 0)
        detached_budget = False
        # 掉线（这一轮没有读者）时，由 api.v1 给出更紧的预算；只能收紧不能放宽。
        resolver = getattr(self._k.capabilities.get("turn_budget"), "detached_limits", None)
        if callable(resolver):
            try:
                override = resolver(req)
            except Exception as exc:  # noqa: BLE001 - 预算查询失败不该打断生成
                self._k.logger.warning("读取掉线预算失败：%s", exc)
                override = None
            if isinstance(override, tuple) and len(override) == 2:
                with contextlib.suppress(TypeError, ValueError):
                    tokens_override = int(override[0] or 0)
                    cost_override = float(override[1] or 0.0)
                    if tokens_override > 0:
                        max_tokens = (
                            min(max_tokens, tokens_override) if max_tokens > 0 else tokens_override
                        )
                        detached_budget = True
                    if cost_override > 0:
                        max_cost = (
                            min(max_cost, cost_override) if max_cost > 0 else cost_override
                        )
                        detached_budget = True
        if max_tokens <= 0 and max_cost <= 0 and max_rounds <= 0:
            return None
        usage = turn.usage
        cost, currency = self._turn_cost(turn, deployment)
        over_tokens = max_tokens > 0 and usage.input_tokens >= max_tokens
        over_cost = max_cost > 0 and cost is not None and cost >= max_cost
        over_rounds = max_rounds > 0 and turn.rounds >= max_rounds
        if not (over_tokens or over_cost or over_rounds):
            return None

        rounds = max(1, turn.rounds)
        elapsed_s = max(0, int(time.monotonic() - started))
        avg_cost = (cost / rounds) if cost is not None else None
        avg_input = usage.input_tokens // rounds
        files = self._budget_files(turn)
        steps = self._budget_steps(turn)
        crossed = [
            name
            for name, hit in (("tokens", over_tokens), ("cost", over_cost), ("rounds", over_rounds))
            if hit
        ]
        todos = ""
        state = self._k.capabilities.get("agent_state")
        session_id = req.conversation_id or ""
        if state is not None and session_id:
            with contextlib.suppress(Exception):
                todos = state.render_todos(session_id) or ""

        lines = ["## 单轮预算用完，先停在这里", ""]
        lines.append("不是失败：我按你设的单轮上限主动停的，已经做完的改动都已落盘。")
        lines.append("")
        limits = []
        if max_tokens > 0:
            limits.append(f"输入 {max_tokens:,} token")
        if max_cost > 0:
            limits.append(self._money(max_cost, currency))
        if max_rounds > 0:
            limits.append(f"{max_rounds} 轮模型调用")
        if detached_budget:
            lines.append("")
            lines.append(
                "这一轮没有页面在连接（挂起/断网），已按**掉线预算**收紧；"
                "回到前台继续时可恢复原来的上限。"
            )
        lines.append(
            f"**这一轮花了**：{rounds} 轮模型调用 / {elapsed_s // 60} 分 {elapsed_s % 60} 秒；"
            f"输入 {usage.input_tokens:,} token（其中缓存命中 {usage.cached_tokens:,}）、"
            f"输出 {usage.output_tokens:,} token"
            + (f" ≈ **{self._money(cost, currency)}**" if cost is not None else "")
            + f"；单轮上限：{'、'.join(limits)}。"
        )
        if cost is None:
            lines.append("")
            lines.append(
                "（这个模型没配价目表，费用算不出来；在设置里补上定价后才能按金额设预算。）"
            )
        if files:
            lines.append("")
            lines.append(f"**改过的文件**（{len(files)} 个）：")
            lines.extend(f"- `{path}`" for path in files)
        else:
            # 只有取证、没有产物的轮次以前和「正常收尾」长得一样，用户只能靠翻
            # 记录才知道一个字没写。收口报告里直接点名。
            lines.append("")
            lines.append(
                "**本轮产物**：没有 `write`/`edit`/`apply_patch`，只有取证。"
            )
        if steps:
            lines.append("")
            lines.append(f"**最后几步**：{' → '.join(steps)}")
        if todos:
            lines.append("")
            lines.append("**待办**：")
            lines.append(todos)
        lines.append("")
        pace = f"平均每轮 {avg_input:,} token"
        if avg_cost is not None:
            pace += f" ≈ {self._money(avg_cost, currency)}"
        lines.append(f"**继续的代价**：{pace}；按这个节奏，再跑 20 轮约 ")
        lines[-1] += (
            f"{self._money(avg_cost * 20, currency)}。" if avg_cost is not None else "未知费用。"
        )
        lines.append("")
        lines.append("怎么继续（回复其中一条即可）：")
        lines.append("1. `继续` —— 新一轮重新计预算，从当前进度接着做")
        lines.append("2. `先收尾` —— 我只整理当前改动、测试结果与遗留项，不再动代码")
        lines.append("3. `换模型 <别名>` —— 换更便宜的模型接着做")
        lines.append("4. 想放宽上限：设置 → 沙箱与 agent → 单轮预算，改完再回复「继续」")
        report = "\n".join(lines)

        payload = {
            "request_id": req.id,
            "conversation_id": req.conversation_id,
            "rounds": rounds,
            "elapsed_ms": elapsed_s * 1000,
            "usage": usage.model_dump(),
            "cost": cost,
            "currency": currency,
            "limits": {
                "max_input_tokens": max_tokens,
                "max_cost": max_cost,
                "max_rounds": max_rounds,
            },
            "reason": crossed[0] if len(crossed) == 1 else "mixed",
            "detached": detached_budget,
            "files": files,
            "steps": steps,
            "report": report,
        }
        return report, payload

    # ---------- goal round 续行（对齐 DSH 的 goal-round driver） ----------

    def _take_steering(self, req: CanonicalRequest) -> InboxClaim | None:
        """步骤边界领取收件箱里的「插话」，作为 user 消息插进当前轮。

        领取不等于删掉：能力返回 `InboxClaim`（条目 + claim_id），下一步开始时
        落定（`_settle_steering`），轮次在下一步开始前结束就放回 next-turn 队首
        （`_release_steering`）。老式能力只返回文本列表时不做领取记账。
        """
        session_id = req.conversation_id or ""
        inbox = self._k.capabilities.get("session_inbox")
        take = getattr(inbox, "take_steering", None)
        if not session_id or not callable(take):
            return None
        try:
            batch = take(session_id)
        except Exception as exc:  # noqa: BLE001 - 插话失败不该打断主流程
            self._k.logger.warning("读取插话失败：%s", exc)
            return None
        if batch is None:
            return None
        if isinstance(batch, InboxClaim):
            items = [item for item in batch.items if _item_has_content(item)]
            claim_id = batch.claim_id
        else:
            # 老式能力：只给文本，没有领取记账。
            items = [
                Item(
                    type="message",
                    role="user",
                    content=[ContentPart(type="text", text=str(text))],
                    # 注入的 user 消息也要带标识：落库时靠它归账（判据 5）。
                    id=f"steer_{uuid.uuid4().hex[:12]}",
                )
                for text in batch or []
                if str(text).strip()
            ]
            claim_id = None
        if not items:
            if claim_id:
                # 领到了却一条都用不了：放回队首，别让这条消息悄悄消失。
                self._release_steering(req, claim_id, "empty")
            return None
        return InboxClaim(items=items, claim_id=claim_id)

    def _settle_steering(self, req: CanonicalRequest, claim_id: str) -> None:
        """下一步真的开始了：这次领取落定，条目不再回到队列。"""
        inbox = self._k.capabilities.get("session_inbox")
        settle = getattr(inbox, "settle_steering", None)
        if not callable(settle):
            return
        try:
            settle(req.conversation_id or "", claim_id)
        except Exception as exc:  # noqa: BLE001 - 落定失败不该打断主流程
            self._k.logger.warning("落定插话失败：%s", exc)

    def _release_steering(self, req: CanonicalRequest, claim_id: str, reason: str) -> None:
        """轮次在下一步开始前结束：整批插话按领取顺序放回 next-turn 队首。"""
        inbox = self._k.capabilities.get("session_inbox")
        release = getattr(inbox, "release_steering", None)
        if not callable(release):
            return
        try:
            release(req.conversation_id or "", claim_id, reason)
        except Exception as exc:  # noqa: BLE001 - 放回失败不该打断主流程
            self._k.logger.warning("放回插话失败：%s", exc)

    async def _publish_compaction(
        self,
        req: CanonicalRequest,
        result: CompactionResult | None,
    ) -> None:
        """压缩留痕：被裁掉的内容进事件流，不进模型。"""
        if result is None:
            return
        surface = result.layers.get("surface") or {}
        if not result.compacted:
            # 没压成也要留痕：strict 模式下「落库失败 → 不裁剪」以前完全看不见，
            # 线上只能靠猜。这里把 reason 写成一条状态事件。
            if surface.get("status") in ("skipped", "conflict"):
                with contextlib.suppress(Exception):
                    await self._k.events.publish(
                        "context.compaction.skipped",
                        {
                            "request_id": req.id,
                            "trace_id": req.trace_id,
                            "conversation_id": req.conversation_id,
                            "reason": str(surface.get("reason") or ""),
                            "status": str(surface.get("status") or ""),
                            "estimated_tokens": result.estimated_tokens_before,
                            "context_window": result.context_window,
                        },
                    )
            return
        payload = {
            "request_id": req.id,
            "trace_id": req.trace_id,
            "conversation_id": req.conversation_id,
            **result.summary(),
        }
        if result.checkpoint_text:
            # 诊断字段：`context.compacted` 的消费方只挑自己认识的键，这里多带一份
            # checkpoint 全文，用来回答「压缩后模型到底看到了什么」。
            payload["checkpoint_text"] = result.checkpoint_text
        if result.layers.get("surface"):
            # 持久 surface 的提交结果：两组 range 与 revision，审计「这一代压了什么」。
            payload["surface"] = result.layers["surface"]
        if result.layers.get("surface_candidate"):
            # 本轮条目还没有 messages.seq、无法提交：把候选交给 api.v1，轮末补提交。
            payload["surface_candidate"] = result.layers["surface_candidate"]
        await self._k.events.publish(
            "context.compacted",
            payload,
        )
        # 全量重压：压缩前一刻的估算已经超过窗口的一半，说明上一代 checkpoint
        # 没有跨轮复用（0.1.158 线上每轮起手 572k→20.8k 就是这种形状）。
        if result.estimated_tokens_before > int(0.5 * max(1, result.context_window)):
            with contextlib.suppress(Exception):
                await self._k.events.publish(
                    "context.compaction.full_recompress",
                    {
                        "request_id": req.id,
                        "conversation_id": req.conversation_id,
                        "estimated_tokens_before": result.estimated_tokens_before,
                        "context_window": result.context_window,
                        "surface": surface,
                    },
                )

    @staticmethod
    def _is_context_overflow(err: GatewayError) -> bool:
        """判断上游错误是不是"上下文装不下"。

        上游对这类错误的说法不统一：LiteLLM 映射成不可重试的 `upstream_error`，
        消息里带着各家自己的措辞。这里按消息识别，识别到了就换成
        "压缩后重试"这条路，而不是直接把错误抛给用户。

        标记表要跟真实厂商对齐——实测智谱的说法是
        `Prompt exceeds max length`（`BadRequestError`），不在常见英文措辞里，
        漏了就会让本该恢复的请求直接失败。
        """
        if err.code == "context_overflow":
            return True
        message = (err.message or "").lower()
        markers = (
            "context length",
            "context_length",
            "maximum context",
            "context window",
            "too many tokens",
            "prompt is too long",
            "prompt too long",
            "prompt exceeds",
            "exceeds max length",
            "exceed max length",
            "input length",
            "reduce the length",
            "上下文超长",
            "上下文长度",
            "超过最大长度",
            "超出最大长度",
            "长度超限",
        )
        return any(marker in message for marker in markers)

    async def _publish_bound(self, bound: CanonicalRequest, req: CanonicalRequest) -> None:
        """请求侧留痕：模型这一轮实际收到的东西（系统块、工具、消息、路由结果）。"""
        await self._k.events.publish(
            "request.bound",
            {
                "request_id": bound.id,
                "conversation_id": bound.conversation_id,
                "request": summarize_request(bound, requested_model=req.model),
            },
        )

    # ---------- 轨迹事件（ADE M4-a） ----------

    async def _publish_turn_event(
        self, event: str, req: CanonicalRequest, **payload: Any
    ) -> None:
        """turn/step/tool 轨迹事件：只给事件流与轨迹页，不影响模型请求。"""
        await self._k.events.publish(
            event,
            {
                "request_id": req.id,
                "trace_id": req.trace_id,
                "conversation_id": req.conversation_id,
                **payload,
            },
        )

    async def _consume_upstream(
        self,
        provider: Any,
        bound: CanonicalRequest,
        req: CanonicalRequest,
        state: _RunState,
        seq: Any,
        started: float,
        clock: dict[str, int] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """消费上游流：过钩子、记账、发事件、往外吐。

        `clock` 记录这一轮的首字节耗时（TTFT），由 step.end 事件带出去。
        """
        kernel = self._k
        upstream = provider.stream(bound).__aiter__()
        try:
            async for ev in upstream:
                if state.ttft_ms is None and ev.type != "start":
                    state.ttft_ms = int((time.monotonic() - started) * 1000)
                if clock is not None and "ttft_ms" not in clock and ev.type != "start":
                    clock["ttft_ms"] = int((time.monotonic() - started) * 1000)
                result = await kernel.hooks.transform("on_stream_event", ev, req=bound, ev=ev)
                if result is DROP:
                    continue
                ev = result
                state.absorb(ev)
                ev.seq = next(seq)
                ev.request_id = req.id
                await kernel.events.publish(
                    "llm.chunk",
                    {"request_id": req.id, "trace_id": req.trace_id, "event": ev.model_dump()},
                )
                yield ev
        finally:
            aclose = getattr(upstream, "aclose", None)
            if aclose is not None:
                await aclose()

    @staticmethod
    def _error_events(
        err: GatewayError, seq: itertools.count, request_id: str
    ) -> list[StreamEvent]:
        return [
            StreamEvent(
                type="error",
                seq=next(seq),
                request_id=request_id,
                code=err.code,
                message=err.message,
                retryable=err.retryable,
            ),
            StreamEvent(type="end", seq=next(seq), request_id=request_id, finish_reason="error"),
        ]

    async def _finalize(
        self, req: CanonicalRequest, resp: CanonicalResponse, rc: RequestContext
    ) -> None:
        kernel = self._k
        try:
            await kernel.hooks.serial("on_llm_post", req=req, resp=resp)
        finally:
            await kernel.events.publish("llm.completed", resp.model_dump())
            await kernel.events.publish(
                "request.finished",
                {
                    "request_id": req.id,
                    "trace_id": req.trace_id,
                    "status": resp.status,
                    "latency_ms": resp.latency_ms,
                },
            )
            if resp.status == "completed" and req.conversation_id:
                await kernel.events.publish(
                    "conversation.turn_completed",
                    {"conversation_id": req.conversation_id, "request_id": req.id},
                )

    # ---------- 工具进度（只用于展示与收尾提醒） ----------

    def _collect_tool_files(self, phase: _ToolPhase, outcome: Any, call: ToolCall) -> None:
        """记下这一次成功的工具调用写了哪些文件（相对路径）。"""
        meta = outcome.meta or {}
        if outcome.name in ("write", "edit"):
            path = str(meta.get("path") or (call.arguments or {}).get("path") or "")
            if path:
                phase.touched_files.add(path)
            if outcome.name == "write" and meta.get("created"):
                phase.created_files += 1
        elif outcome.name == "bash":
            changed = [str(path) for path in (meta.get("changed_files") or [])]
            created = [str(path) for path in (meta.get("created_files") or [])]
            deleted = [str(path) for path in (meta.get("deleted_files") or [])]
            if changed or created or deleted:
                # 命令前后工作区快照的 diff：heredoc/脚本写文件也逃不掉。
                phase.created_files += len(created)
                phase.touched_files.update(changed)
                phase.touched_files.update(created)

    def _merge_round_files(self, turn: _Turn, phase: _ToolPhase) -> None:
        """把一轮工具调用写过的文件并进本 turn 的进度。"""
        turn.written_files.update(phase.touched_files)
        turn.created_files += phase.created_files

    # ---------- 单轮提醒：打转 / 压缩抖动 / 只读长跑 ----------
    #
    # DSH 核心不设单轮预算：`dsh-agent-loop` 的 Known Limitations 明确把「限制失控
    # 轮次」交给宿主在 `agent/turn-stopping` 这类扩展点上自己实现；DSH 自己对
    # 退化的处理只有 dsh-repeat-tool-reminder 那种「完全相同调用 3/5/8 次就提醒」，
    # 从不判断「这一轮算不算有进展」。
    #
    # Portico 以前在宿主这一半上做了个「无进展熔断」，按「有没有写正文/改文件」判，
    # 把「在一堆没读过的文件里取证」算成空转（线上 sess_a6156a5ecc34474e：40 轮里
    # 每一轮都在读没读过的文件、搜没搜过的符号，照样被收口）。判「进展」这件事本身
    # 就不可靠：线上 202 个 turn 里 38% ≥40 轮、输入 token p90 13.9M，正常取证和
    # 空转在工具形状上区分不开。
    #
    # 所以这里只保留**提醒**（对齐 DSH：提醒、不阻断），停不停交给两条明确的线：
    #   1. 单轮预算（max_turn_input_tokens / max_turn_cost）——数字到了就停，账单
    #      写清是哪条上限，可解释、可复现、不猜模型动机；
    #   2. 用户自己点停止（状态条实时显示轮次/工具数/压缩次数/token）。
    #
    # 提醒本身仍然要拿证据，否则就是噪音。三类触发：
    #   - 原地打转：连续多轮读的都是已读内容（取证指纹 + 已读区间，见 _record_evidence）；
    #   - 压缩抖动：一轮里压缩次数到线（上下文装不住，模型在「读→压缩→重读」里转）；
    #   - 只读长跑：连续多轮没有可见正文、也没动过文件（用户看不到进展）。
    #
    # 每条每 turn 只提醒一次，只注入系统消息，绝不收口。

    def _stall_limits(self) -> tuple[int, int, int]:
        """返回（打转提醒轮数, 压缩抖动提醒次数, 只读长跑提醒轮数）；0 = 该项关闭。"""
        agent = getattr(self._k.config, "agent", None)
        nudge = max(0, int(getattr(agent, "no_progress_nudge_rounds", 0) or 0))
        compaction = max(0, int(getattr(agent, "no_progress_compaction_rounds", 0) or 0))
        silence = max(0, int(getattr(agent, "no_progress_silence_rounds", 0) or 0))
        return nudge, compaction, silence

    def _record_evidence(
        self, turn: _Turn, calls: list[ToolCall], outputs: list[Item]
    ) -> tuple[list[str], list[tuple[str, int]]]:
        """记下本轮的取证指纹，返回（新指纹, 重复指纹及其首次出现的轮号）。

        「重复」判的是「同一次调用 + 同一份返回」，不是只看参数：

        - `read` 按行区间判：这次要读的区间已经被读过 → 重复（换 offset 重读同一段也算）；
        - 其它工具按「参数指纹 + 结果摘要」判：参数一样、读回来的内容变了 → 新信息；
        - 压缩之后的重读不算重复（压缩把原文换成了摘要，模型确实得再看一遍）。
        """
        fresh: list[str] = []
        repeats: list[tuple[str, int]] = []
        texts = {
            item.call_id: "".join(part.text or "" for part in item.content)
            for item in outputs
            if item.type == "function_call_output" and item.call_id
        }
        for call in calls:
            if call.name in _PROGRESS_TOOLS:
                continue
            span = _read_span(call)
            if span is not None:
                path, start, end = span
                label = f"read:{path}:{start}-{end}"
                spans = turn.read_coverage.setdefault(path, [])
                covered = _covered_round(spans, start, end)
                if covered is not None and covered > turn.last_compaction_round:
                    repeats.append((label, covered))
                    continue
                spans.append((start, end, turn.rounds))
                fresh.append(label)
                continue
            digest = _evidence_digest(texts.get(call.call_id) or "")
            key = f"{_evidence_key(call)}|{digest}"
            first = turn.evidence_seen.get(key)
            if first is None or first <= turn.last_compaction_round:
                turn.evidence_seen[key] = turn.rounds
                fresh.append(key)
            else:
                repeats.append((key, first))
        return fresh, repeats

    def _stall_nudge(
        self,
        turn: _Turn,
        *,
        text_chars: int,
        calls: list[ToolCall],
        phase: _ToolPhase,
    ) -> Item | None:
        """每轮结束看一眼：要不要给模型补一句提醒（只提醒，永远不收口）。"""
        nudge_at, compaction_at, silence_at = self._stall_limits()
        if nudge_at <= 0 and compaction_at <= 0 and silence_at <= 0:
            return None
        turn.silent_rounds = 0 if text_chars > 0 else turn.silent_rounds + 1
        wrote = bool(phase.touched_files or phase.created_files)
        state_moved = any(call.name in _PROGRESS_TOOLS for call in calls)
        fresh, repeats = self._record_evidence(turn, calls, phase.outputs)
        turn.last_repeats = repeats
        if text_chars > 0 or wrote or state_moved or fresh:
            turn.no_progress_rounds = 0
        else:
            turn.no_progress_rounds += 1
        # 轮次上限优先：它解释「为什么这一轮该收尾了」，比「打转」更直接。
        round_limit = self._round_limit()
        round_warn_at = max(1, int(round_limit * self._ROUND_WARN_RATIO))
        if round_limit > 0 and not turn.round_nudged and turn.rounds >= round_warn_at:
            turn.round_nudged = True
            return self._stall_nudge_rounds(turn, round_limit, round_warn_at)
        # 压缩抖动优先：它在解释「为什么打转」，说清楚比催「动手」有用。
        if (
            compaction_at > 0
            and not turn.thrash_nudged
            and turn.compactions >= compaction_at
        ):
            turn.thrash_nudged = True
            return self._stall_nudge_thrash(turn, compaction_at)
        if (
            nudge_at > 0
            and not turn.no_progress_nudged
            and turn.no_progress_rounds >= nudge_at
        ):
            turn.no_progress_nudged = True
            return self._stall_nudge_loop(turn)
        if (
            silence_at > 0
            and not turn.silent_nudged
            and turn.silent_rounds >= silence_at
            and not turn.written_files
            and not turn.created_files
        ):
            turn.silent_nudged = True
            return self._stall_nudge_silence(turn)
        return None

    def _stall_nudge_loop(self, turn: _Turn) -> Item:
        """原地打转：点名重复读的地方，要求换角度或直接动手。"""
        targets = "、".join(
            f"`{_evidence_label(key)}`（第 {first} 轮读过）"
            for key, first in turn.last_repeats[:3]
        )
        what = f"：{targets}" if targets else ""
        return Item(
            type="message",
            role="system",
            content=[
                ContentPart(
                    type="text",
                    text=(
                        f"[打转提醒] 你已经连续 {turn.no_progress_rounds} 轮读的是同一批地方{what}，"
                        "这些内容已经在上文里，再读一遍不会有新信息，这一轮也还没有改任何文件。"
                        "先判断一下：证据够就直接给结论、或者动手改文件（write/edit）；"
                        "不够就换一个角度（换文件、换关键词、看调用方），别再把同一处取一遍。"
                        "如果你判断这条线索是死路，直接给结论或说明缺什么。"
                    ),
                )
            ],
        )

    def _stall_nudge_silence(self, turn: _Turn) -> Item:
        """只读长跑且一句话没说：提醒先给判断或先落盘，但不停。"""
        targets = "、".join(f"`{_evidence_label(key)}`" for key, _ in turn.last_repeats[:2])
        tail = f"（最近在重复看：{targets}）" if targets else ""
        return Item(
            type="message",
            role="system",
            content=[
                ContentPart(
                    type="text",
                    text=(
                        f"[进度提醒] 这一轮你已经连续 {turn.silent_rounds} 轮只读，"
                        "没有给用户任何可见输出，也还没有动过文件。"
                        "取证本身不算错，但别把结论只留在上下文里：先回一句当前判断"
                        "（查到了什么、下一步改哪里），或者先把最小改动写到文件上，再继续读。"
                        + tail
                    ),
                )
            ],
        )

    def _stall_nudge_thrash(self, turn: _Turn, compaction_at: int) -> Item:
        """压缩抖动：说明白「瓶颈是上下文，不是信息」，要求先落盘。"""
        return Item(
            type="message",
            role="system",
            content=[
                ContentPart(
                    type="text",
                    text=(
                        f"[上下文抖动] 这一轮上下文已经被压缩 {turn.compactions} 次："
                        "每次压缩都会把刚读到的代码换成摘要，你下一轮只能再读一遍。"
                        "现在的瓶颈不是信息不够，是上下文装不住：先把已经定下来的结论"
                        "落到文件或 todo（哪怕只是骨架/注释），再继续读。"
                        "如果你确实是在按计划推进，可以忽略这条提醒。"
                    ),
                )
            ],
        )

    def _round_limit(self) -> int:
        """单轮轮次上限；0 = 不限。"""
        agent = getattr(self._k.config, "agent", None)
        return max(0, int(getattr(agent, "max_turn_rounds", 0) or 0))

    def _stall_nudge_rounds(self, turn: _Turn, limit: int, warned_at: int) -> Item:
        """快到轮次上限：要求先把结论落盘，剩下的等用户决定。"""
        return Item(
            type="message",
            role="system",
            content=[
                ContentPart(
                    type="text",
                    text=(
                        f"[轮次提醒] 这一轮已经跑了 {turn.rounds} 轮模型调用，"
                        f"距单轮上限 {limit} 轮只剩 {max(0, limit - turn.rounds)} 轮"
                        f"（{warned_at} 轮起提醒）。到线会按预算暂停，不是失败。"
                        "先把已经定下来的结论落盘（改文件 / 写文档 / 提交 / 更新 todo），"
                        "再决定下一步；不要把没验证的东西留在上下文里等下一轮。"
                    ),
                )
            ],
        )

    def _dangling_limits(self) -> int:
        """本轮最多为「只回计划」催几次；0 = 关闭。"""
        agent = getattr(self._k.config, "agent", None)
        return max(0, int(getattr(agent, "dangling_nudge_limit", 2) or 0))

    def _filler_guard_enabled(self) -> bool:
        """退化正文折叠开关（默认开：折叠只改历史，不阻断这一轮）。"""
        agent = getattr(self._k.config, "agent", None)
        return bool(getattr(agent, "filler_loop_guard", True))

    def _filler_nudge_limit(self) -> int:
        """本轮最多为「退化正文」提醒几次；0 = 只折叠。"""
        agent = getattr(self._k.config, "agent", None)
        return max(0, int(getattr(agent, "filler_nudge_limit", 2) or 0))

    def _dangling_nudge(self, turn: _Turn, text: str) -> Item | None:
        """给「停在冒号后面」的模型补一条系统催办（不落用户消息）。

        只在这一轮确实动过工具、且催促次数没用完时触发：新开的纯问答轮里
        一句以冒号结尾的话不该被打断。
        """
        if self._dangling_limits() <= 0 or turn.dangling_nudges >= self._dangling_limits():
            return None
        if turn.tool_calls <= 0:
            return None
        if not _looks_like_dangling_plan(text):
            return None
        return Item(
            type="message",
            role="system",
            content=[
                ContentPart(
                    type="text",
                    text=(
                        "[续行提醒] 你上一条消息停在「：」后面，但没有发出任何工具调用，"
                        "这一轮就要结束了。不要只描述计划：现在直接调用需要的工具"
                        "（bash / read / grep / edit / write …）执行下一步。"
                        "如果确实已经做完，请给出明确结论，不要留下悬空的句子。"
                    ),
                )
            ],
        )

    def _todo_close_enabled(self) -> bool:
        """收尾时是否提醒「做完的 todo 勾掉」；默认开。"""
        agent = getattr(self._k.config, "agent", None)
        return bool(getattr(agent, "todo_close_reminder", True))

    def _todo_close_on_question_enabled(self) -> bool:
        """正文以问号收尾时是否仍发收尾提醒（换一套「只勾状态、不动手」的说法）。"""
        agent = getattr(self._k.config, "agent", None)
        return bool(getattr(agent, "todo_close_reminder_on_question", True))

    def _todo_close_nudge(
        self, turn: _Turn, req: CanonicalRequest, text: str
    ) -> Item | None:
        """收尾前提醒模型把已经做完的 todo 勾掉（每轮最多一次）。

        线上真实案例：一轮里功能、测试、提交都做完了，todo 里还挂着 3 条
        pending / in_progress（模型只在开头写过一次 todo，之后没再更新）。
        这些陈旧项会被下一轮的「续行决策」当成「还没做完」：goal 会被重新
        arm、`_continue_after_dangling` 会据此再开 4 轮，白烧 token。

        触发条件刻意收窄，避免把「模型正在等用户回答」当成没做完：

        - 这一轮确实动过手（写过文件，或至少两次工具调用）；
        - 每轮只提醒一次：模型不理它就直接收尾，不会循环。

        正文以问号收尾（模型在等用户回答）时**不再整个跳过**，只换一套说法：
        不催它继续动手，只要求把其实已经做完的项标成 completed。线上真实漏账
        （sess_ebc226ac28b04bac「费用计算」）：一轮里 tag 推了、CI 全绿、镜像推了，
        最后一句「需要我后续跟进吗？」把提醒整个挡掉，任务树停在 3/4 = 75%，
        账面再没结过。`agent.todo_close_reminder_on_question=false` 可回退旧行为。
        """
        if not self._todo_close_enabled() or turn.todo_reminded:
            return None
        if not (turn.written_files or turn.created_files or turn.tool_calls >= 2):
            return None
        asking = (text or "").rstrip().endswith(("？", "?"))
        if asking and not self._todo_close_on_question_enabled():
            return None
        state = self._k.capabilities.get("agent_state")
        session_id = req.conversation_id or ""
        if state is None or not session_id:
            return None
        try:
            todos = list(state.list_todos(session_id))
        except Exception:  # noqa: BLE001 - 读 todo 失败不该影响这一轮收尾
            return None
        pending = [
            todo
            for todo in todos
            if str(getattr(todo, "status", "")) in ("pending", "in_progress")
        ]
        if not pending:
            return None
        turn.todo_reminded = True
        marks = {"in_progress": "进行中", "pending": "待办"}
        shown = "；".join(
            f"{str(getattr(todo, 'content', '')).strip()[:60]}（"
            f"{marks.get(str(getattr(todo, 'status', '')), '未完成')}）"
            for todo in pending[:5]
        )
        tail = f"，共 {len(pending)} 项" if len(pending) > 5 else ""
        if asking:
            # 模型在等用户回答：只勾状态，不催它继续动手，也不许它改口或重复问题。
            body = (
                f"[收尾提醒] 你正在等用户回答：不要因为这条提醒继续动手，也不要改动你要问的问题。"
                f"但这一轮你动过手，todo 里还有未完成项：{shown}{tail}。"
                "如果其中有些其实已经做完（代码改了、测试过了、tag 推了），请只调用一次 "
                "todo_write 把这些项标成 completed，然后直接收尾：不要再重复一遍你的问题，"
                "也不要重复、改写或重新总结你刚才的结论；"
                "如果确实没做完，就保持原样、直接收尾。"
            )
        else:
            body = (
                f"[收尾提醒] 这一轮你动过手，但 todo 里还有未完成项：{shown}{tail}。"
                "如果它们其实已经做完（代码改了、测试过了），请立刻调用 todo_write "
                "把这些项标成 completed，然后直接收尾：不要重复、改写或重新总结你刚才的结论；"
                "如果确实没做完，直接继续做，不要只给结论。"
            )
        return Item(
            type="message",
            role="system",
            content=[ContentPart(type="text", text=body)],
        )

    # ---------- 工具运行时 ----------

    async def _tool_phase(
        self,
        bound: CanonicalRequest,
        runtime: Any,
        calls: list[ToolCall],
        *,
        req: CanonicalRequest,
        seq: Any,
        phase: _ToolPhase,
        round_no: int = 0,
    ) -> AsyncIterator[StreamEvent]:
        """判定并执行一批工具调用，结果条目收进 `phase.outputs`。

        两条「整批不动」的规则，都是为了不留下悬空的调用：

        - 只要有一个调用没在网关注册，整批都不执行：这一轮归客户端，行为与 H-3
          之前完全一致。混着执行会让模型看到一半结果、另一半没有下文。
        - 只要有一个调用要等人工确认，整批都不执行：部分执行后恢复时，说不清
          哪些已经做过。
        """
        if not calls:
            return
        session_id = req.conversation_id or ""
        # 会话工作区：api.v1 把会话记录里的 workspace 放进请求元数据，
        # 这里只做透传——工具按它解析路径，模型与前端都不能另行指定。
        workspace = str(req.metadata.get("workspace") or "")
        context = {
            "session_id": session_id,
            "workspace": workspace or None,
            # 部署工具按项目解析 target；只认服务端写入的 project_id，
            # 模型/前端都没有机会自己指定。
            "project_id": str(req.metadata.get("project_id") or ""),
            # goal 工具的权限判定：只有用户直接发起的轮次才能 create/edit/pause/resume；
            # 自动续行的 goal round 允许 complete/blocked。
            "human": bool(req.metadata.get("human")) and not bool(req.metadata.get("node_id")),
            "goal_round": bool(req.metadata.get("goal_round")),
        }
        requested = {tool.name: tool.requires_approval for tool in bound.tools}
        # 轨迹：先记「要调什么」，再判定与执行；结果由 tool.completed 留痕。
        for call in calls:
            await self._publish_turn_event(
                "tool.call",
                req,
                round=round_no,
                call_id=call.call_id,
                name=call.name,
                arguments=call.arguments,
            )
        decisions = []
        for call in calls:
            decisions.append(
                (
                    call,
                    await runtime.decide(
                        call,
                        session_id=session_id,
                        request_id=req.id,
                        requested_approval=bool(requested.get(call.name)),
                    ),
                )
            )

        if any(d.action == "passthrough" for _, d in decisions):
            phase.passthrough = True
            return

        # 子 Agent 没有人工确认入口：审批范围在派发时固定，需审批的调用直接拒绝；
        # 提问同理——没人能回答，直接收掉，别让它挂在那儿等一个不会来的答案。
        delegated = bool(req.metadata.get("node_id"))
        if delegated:
            for call, decision in decisions:
                if decision.action != "suspend":
                    continue
                if getattr(decision, "human_input", None) is not None:
                    deny_question = getattr(runtime, "deny_human_input", None)
                    if deny_question is not None:
                        deny_question(call.call_id, session_id=session_id)
                    continue
                deny = getattr(runtime, "decide_approval", None)
                if deny is not None:
                    deny(call.call_id, session_id=session_id, decision="deny")
            decisions = [
                (
                    call,
                    await runtime.decide(
                        call,
                        session_id=session_id,
                        request_id=req.id,
                        requested_approval=bool(requested.get(call.name)),
                    ),
                )
                for call, _ in decisions
            ]

        suspends = [(call, d) for call, d in decisions if d.action == "suspend"]
        if suspends:
            for call, decision in suspends:
                human = getattr(decision, "human_input", None)
                if human is not None:
                    # 提问通道：等的是**答案**，不是「准不准执行」。事件类型分开，
                    # 前端才不会拿审批卡去渲染一道问题。
                    await self._k.events.publish(
                        "tool.human_input_required",
                        {
                            "request_id": req.id,
                            "trace_id": req.trace_id,
                            "conversation_id": req.conversation_id,
                            "call_id": call.call_id,
                            "name": call.name,
                            "arguments": call.arguments,
                            "reason": decision.reason,
                            "human_input": human.model_dump(mode="json"),
                        },
                    )
                    yield StreamEvent(
                        type="tool.human_input_required",
                        seq=next(seq),
                        request_id=req.id,
                        call_id=call.call_id,
                        name=call.name,
                        arguments=call.arguments,
                        status="pending",
                        message=decision.reason,
                        # 问题正文与候选项只给界面（meta 不回灌模型）。
                        meta={
                            "input_id": human.input_id,
                            "question": human.question,
                            "options": list(human.options),
                        },
                    )
                    continue
                await self._k.events.publish(
                    "tool.approval_required",
                    {
                        "request_id": req.id,
                        "trace_id": req.trace_id,
                        "conversation_id": req.conversation_id,
                        "call_id": call.call_id,
                        "name": call.name,
                        "arguments": call.arguments,
                        "reason": decision.reason,
                        "approval": decision.approval.model_dump(mode="json")
                        if decision.approval
                        else None,
                    },
                )
                yield StreamEvent(
                    type="tool.approval_required",
                    seq=next(seq),
                    request_id=req.id,
                    call_id=call.call_id,
                    name=call.name,
                    arguments=call.arguments,
                    status="pending",
                    message=decision.reason,
                )
            phase.suspended = True
            return

        # 走过审批判定的调用（决定里带 approval 记录）：执行侧的 fail-closed 只认它们
        # （判据 10）。没经过审批的工具不在此列，查不到记录是正常状态，不能拦。
        approval_required = {
            call.call_id
            for call, decision in decisions
            if getattr(decision, "approval", None) is not None
        }
        for call, decision in decisions:
            if decision.action == "passthrough":
                continue  # 上面已经整批返回了，这里只是防御
            # 执行前先发一条 SSE：前端可显示“正在执行工具 + 已耗时”，
            # 否则长时间工具期间界面只有静态的“正在思考…”。
            yield StreamEvent(
                type="tool.start",
                seq=next(seq),
                request_id=req.id,
                call_id=call.call_id,
                name=call.name,
                arguments=call.arguments,
                status="running",
            )
            # 「这次调用是否经过审批判定」通过 context 传给执行侧：那是已有的
            # dict 参数，外部 runtime 实现不会因为多一个 kwargs 就崩（判据 10 的
            # fail-closed 只对走过审批的调用生效）。
            call_context = dict(context or {})
            call_context["approval_required"] = call.call_id in approval_required
            outcome = await runtime.execute(
                call, session_id=session_id, request_id=req.id, context=call_context
            )
            if delegated and outcome.status == "denied":
                outcome.output = DELEGATION_DENIED_REASON
                if outcome.error is not None:
                    # 子 Agent 越权被自动拒绝：原因换成越权说明，码仍是审批拒绝。
                    outcome.error.reason = DELEGATION_DENIED_REASON
            item = tool_result_item(outcome)
            phase.outputs.append(item)
            if outcome.status == "ok":
                self._collect_tool_files(phase, outcome, call)
            await self._k.events.publish(
                "tool.completed",
                {
                    "request_id": req.id,
                    "trace_id": req.trace_id,
                    "conversation_id": req.conversation_id,
                    "round": round_no,
                    "call_id": outcome.call_id,
                    "name": outcome.name,
                    "status": outcome.status,
                    "duration_ms": outcome.duration_ms,
                    "truncated": outcome.truncated,
                    "meta": outcome.meta,
                },
            )
            yield StreamEvent(
                type="tool_result",
                seq=next(seq),
                request_id=req.id,
                call_id=outcome.call_id,
                name=outcome.name,
                # 用条目里那份（已脱敏）的正文：事件流也是会被人看见、还会被
                # 崩溃恢复当成工具结果回灌历史的，不能留明文凭据。
                output=item.text(),
                status=outcome.status,
                meta=outcome.meta or None,
                error=outcome.error.model_dump(exclude_none=True) if outcome.error else None,
            )

    async def _run_rounds(
        self,
        *,
        bound: CanonicalRequest,
        provider: Any,
        deployment: Deployment,
        runtime: Any,
        req: CanonicalRequest,
        state: _RunState,
        seq: Any,
        started: float,
        turn: _Turn,
        resume: bool,
    ) -> AsyncIterator[StreamEvent]:
        """跑完「模型回合 → 工具回合」的循环。

        `resume` 为真时跳过第一轮模型调用：历史末尾挂着没拿到结果的工具调用，
        先把它们处理掉（执行或回填拒绝），再让模型接着往下想。
        """
        turn.bound = bound
        if resume and runtime is not None:
            phase = _ToolPhase()
            async for ev in self._tool_phase(
                bound,
                runtime,
                pending_calls(bound.items),
                req=req,
                seq=seq,
                phase=phase,
                round_no=0,
            ):
                yield ev
            turn.items.extend(phase.outputs)
            if phase.suspended:
                turn.suspended = True
                return
            if phase.outputs:
                bound = _append_items(bound, phase.outputs)
                turn.bound = bound

        while True:
            round_no = turn.rounds + 1
            round_started = time.monotonic()
            clock: dict[str, int] = {}
            # 单轮预算：跑完一轮才检查，保证已经做完的事不白费；超了就停在这里
            # 把账单和进度讲清楚，等用户决定怎么继续（不是失败，也不自动续跑）。
            if turn.rounds > 0:
                paused = self._budget_gate(turn, deployment, req, started)
                if paused is not None:
                    report, payload = paused
                    await self._k.events.publish("budget.paused", payload)
                    turn.items.append(
                        Item(
                            type="message",
                            role="assistant",
                            # 账单只给人看：打上标记，回放历史时被过滤掉，不能当成
                            # 「助手说过的话」再发回模型（里面是 token/费用/文件清单）。
                            vendor={"portico.kind": "budget_report"},
                            content=[ContentPart(type="text", text=report)],
                        )
                    )
                    state.finish_reason = "budget"
                    turn.budget_paused = True
                    yield StreamEvent(
                        type="text.delta", index=0, text=report, seq=next(seq), request_id=req.id
                    )
                    yield StreamEvent(
                        type="end",
                        seq=next(seq),
                        request_id=req.id,
                        finish_reason="budget",
                    )
                    return
            await self._publish_turn_event("step.start", req, round=round_no)
            if turn.pending_claim:
                # 这一步真的开始了：上一步末尾领取的插话落定（DSH：步骤开始即落定）。
                self._settle_steering(req, turn.pending_claim)
                turn.pending_claim = None
            # 同一个 turn 里复用已有的压缩结果（见 previous）：只有逼近窗口才重压，
            # 否则每轮都改写前缀会让厂商的提示缓存全部失效。
            compaction = await self._compact(
                bound,
                deployment,
                trigger="pressure",
                previous=turn.compaction,
                observed_tokens=turn.last_input_tokens or None,
                degrade=turn.filler_rounds >= 2,
            )
            if compaction is not None and compaction.compacted:
                turn.compaction = compaction
                turn.compactions += 1
                turn.last_compaction_round = turn.rounds
                # 压缩把读过的东西换成了摘要：之前记的取证指纹/已读区间全部作废，
                # 否则「压缩后重读」会被一直判成重复，也会让这两个表无限增长。
                turn.evidence_seen.clear()
                turn.read_coverage.clear()
                bound = compaction.request
            turn.bound = bound
            await self._publish_compaction(bound, compaction)
            await self._publish_bound(bound, req)
            self._check_tool_consistency(bound)
            try:
                upstream = self._consume_upstream(provider, bound, req, state, seq, started, clock=clock)
                try:
                    async for ev in upstream:
                        yield ev
                finally:
                    await upstream.aclose()
            except GatewayError as err:
                # 上游说上下文装不下：压缩得更狠一点再试。
                # 已经吐过正文就不能重试了——客户端会收到两段内容。
                if not self._is_context_overflow(err) or state.texts:
                    raise
                for attempt in range(self._OVERFLOW_MAX_ATTEMPTS):
                    retry = await self._compact(bound, deployment, trigger="context-overflow")
                    if retry is None or not retry.compacted:
                        raise
                    turn.compaction = retry
                    bound = retry.request
                    turn.bound = bound
                    await self._publish_compaction(bound, retry)
                    await self._publish_bound(bound, req)
                    state.reset()
                    self._check_tool_consistency(bound)
                    try:
                        upstream = self._consume_upstream(provider, bound, req, state, seq, started, clock=clock)
                        try:
                            async for ev in upstream:
                                yield ev
                        finally:
                            await upstream.aclose()
                        break
                    except GatewayError as retry_err:
                        if not self._is_context_overflow(retry_err) or state.texts:
                            raise
                        if attempt == self._OVERFLOW_MAX_ATTEMPTS - 1:
                            raise

            round_items = state.items()
            round_usage = state.usage.model_copy(deep=True)
            text_chars = sum(
                len("".join(part.text or "" for part in item.content))
                for item in round_items
                if item.type == "message"
            )
            turn.usage = _merge_usage(turn.usage, state.usage)
            turn.rounds += 1
            # 厂商回报的输入 token 是本轮真实 prompt 大小：下一轮压缩拿它校准
            # 字符估算（中文按 0.6 字/token 估会低估 20%~40%），否则压力阈值
            # 实际被放大到十几万 token，flash 类模型已经在退化区里打转了。
            turn.last_input_tokens = int(round_usage.input_tokens or 0)
            # 持久 surface 的 anchored 锚点：每轮模型调用后落真实 usage。下一轮
            # 压缩用 observed_prev + estimate(增量)，而不是整份估算乘系数。
            surface_cap = self._k.capabilities.get("context_surface")
            observe = getattr(surface_cap, "observe", None)
            if callable(observe) and req.conversation_id and turn.last_input_tokens:
                with contextlib.suppress(Exception):
                    observe(
                        req.conversation_id,
                        observed_tokens=turn.last_input_tokens,
                        model=f"{deployment.provider}/{deployment.model}",
                        deployment=deployment.model,
                    )
            calls = [
                ToolCall(call_id=item.call_id, name=item.name or "", arguments=item.arguments or {})
                for item in round_items
                if item.type == "function_call" and item.call_id
            ]
            turn.tool_calls += len(calls)
            await self._publish_turn_event(
                "step.end",
                req,
                round=round_no,
                duration_ms=int((time.monotonic() - round_started) * 1000),
                ttft_ms=clock.get("ttft_ms"),
                usage=round_usage.model_dump(),
                text_chars=text_chars,
                tool_calls=len(calls),
                finish_reason=state.finish_reason,
            )
            state.clear_content()

            assistant_text = "".join(
                part.text or ""
                for item in round_items
                if item.type == "message" and item.role == "assistant"
                for part in item.content
            )
            # 先把「裸闭合标签残片」剥掉再判其它：厂商把 DSML 块转成结构化调用后
            # 会把它留在正文末尾，留着就是下一轮的坏范例；剥掉之后正文的真实结尾
            # （经常是「…先验证：」）才能被下面的悬空计划判据看见。
            round_items, assistant_text, residue = _strip_markup_residue(
                round_items, assistant_text
            )
            if residue:
                self._k.logger.info(
                    "剥掉正文末尾的裸调用标记残片（第 %s 轮：%s 字符）", round_no, residue
                )
            degraded = degenerate_output(assistant_text)
            if degraded is not None:
                # 退化输出不能自动续行：继续把重复冒号喂回模型只会放大。
                # 这一轮按失败收口，让用户看到明确原因并换模型/新会话。
                turn.items.extend(round_items)
                agent_state = self._k.capabilities.get("agent_state")
                block = getattr(agent_state, "block_for_degenerate", None)
                if req.conversation_id and callable(block):
                    try:
                        block(
                            req.conversation_id,
                            reason=f"模型输出退化（{degraded}）",
                        )
                    except Exception as exc:  # noqa: BLE001 - 记录失败别盖住原始错误
                        self._k.logger.warning("退化时 block goal 失败：%s", exc)
                raise DegenerateOutput(
                    f"模型输出退化（{degraded}），本轮已停止，请重试或切换模型。",
                    details={"reason": degraded, "round": round_no},
                )

            # 语义级退化：正文退化成「现在调用。执行。好。」这类动作碎片。
            # 这一轮的工具调用是合法的、活也在真干，所以**不阻断**；只做两件事：
            # ① 正文折叠成占位再入库，下一轮不再被自己的复读带节奏（切断自回归）；
            # ② 下一次请求尾部追加一条提醒（每 turn 最多 filler_nudge_limit 次）。
            filler = filler_loop(assistant_text) if self._filler_guard_enabled() else None
            if filler is not None:
                turn.filler_rounds += 1
                await self._k.events.publish(
                    "turn.filler",
                    {
                        "request_id": req.id,
                        "trace_id": req.trace_id,
                        "conversation_id": req.conversation_id,
                        "round": round_no,
                        "reason": filler,
                        "chars": len(assistant_text),
                        "tail": assistant_text[-400:],
                    },
                )
                self._k.logger.warning(
                    "助手正文退化成动作复读（第 %s 轮：%s），已折叠入库", round_no, filler
                )
                round_items = _collapse_filler_text(round_items)
                assistant_text = FILLER_PLACEHOLDER
                if turn.filler_nudged < self._filler_nudge_limit():
                    turn.filler_nudge_pending = True
                # T4：同一 turn 里 filler ≥2 次 → 下一步压到 degrade，并记一轮退化。
                # 连续两轮退化才标 poisoned；只标记、暂停 goal，绝不自动 reset。
                if turn.filler_rounds >= 2 and not turn.filler_degraded:
                    turn.filler_degraded = True
                    surface_cap = self._k.capabilities.get("context_surface")
                    record = getattr(surface_cap, "record_degradation", None)
                    health = None
                    if callable(record):
                        with contextlib.suppress(Exception):
                            health = record(req.conversation_id, degraded=True)
                    await self._k.events.publish(
                        "context.degraded",
                        {
                            "request_id": req.id,
                            "trace_id": req.trace_id,
                            "conversation_id": req.conversation_id,
                            "round": round_no,
                            "filler_rounds": turn.filler_rounds,
                            "health": health or {},
                        },
                    )
                    if health and health.get("poisoned"):
                        state_cap = self._k.capabilities.get("agent_state")
                        pause = getattr(state_cap, "pause_for_human", None)
                        if callable(pause):
                            with contextlib.suppress(Exception):
                                pause(req.conversation_id)
                # 实时通道：用户已经看到了那串复读；这里把最终形态再发一次，
                # 前端据此把气泡内容替换成占位（`text.done` 不落库，不会重复）。
                yield StreamEvent(
                    type="text.done",
                    seq=next(seq),
                    request_id=req.id,
                    text=FILLER_PLACEHOLDER,
                )

            # 模型把工具调用写成了文本标记（完整块、或只有闭标签的半截块）：
            # 正文一律清洗（坏范例不进历史）；完整块能解析就直接复原成真正的
            # 工具调用，解析不了再走下面的「重试一次」。
            markup = self._tool_markup_in(round_items)
            recovered: list[ToolCall] = []
            markup_exhausted = False
            if markup is not None:
                if not calls and runtime is not None:
                    recovered = self._recover_markup_calls(assistant_text, bound, round_items)
                    calls = recovered
                    turn.tool_calls += len(recovered)
                # 调用已经由结构化通道拿到（或刚从完整块复原）时静默删标记：
                # 那段真的执行了，再插一句「已丢弃」既是噪音，又会被模型当成
                # 新的标记形态照抄（线上 20:54 那一轮每段正文后面都跟一条）。
                round_items = self._redact_markup(
                    round_items, note=None if calls else REDACTED
                )
                await self._k.events.publish(
                    "turn.markup",
                    {
                        "request_id": req.id,
                        "trace_id": req.trace_id,
                        "conversation_id": req.conversation_id,
                        "round": round_no,
                        "marker": markup,
                        "recovered": [call.name for call in recovered],
                        "retry": turn.markup_retries,
                        "tail": assistant_text[-400:],
                    },
                )
                self._k.logger.warning(
                    "模型把工具调用写成了文本标记（%s，第 %s 轮，复原 %s 个调用，已重试 %s 次）",
                    markup,
                    round_no,
                    len(recovered),
                    turn.markup_retries,
                )

            if not calls and markup is not None:
                # 这一轮一个结构化调用都没有、也复原不出来。
                if runtime is not None and turn.markup_retries < self._markup_retry_limit():
                    # 先救一次：注入格式纠正，再要一轮。
                    turn.items.extend(round_items)
                    turn.markup_retries += 1
                    bound = _append_items(bound, [*_for_model(round_items), _markup_retry_nudge(markup)])
                    turn.bound = bound
                    continue
                if runtime is None or self._markup_retry_limit() <= 0:
                    # 没有工具可调（重试也调不出来），或者显式关掉了重试：判失败。
                    # 把标记当回答收下比判死更糟——用户会以为活干完了。
                    turn.items.extend(round_items)
                    raise ToolCallMarkup(
                        f"模型把工具调用写成了文本标记（{markup}），这一轮作废："
                        "本轮没有结构化工具调用，正文里的调用标记不会被执行。",
                        details={
                            "marker": markup,
                            "round": round_no,
                            "retries": turn.markup_retries,
                            "tail": assistant_text[-400:],
                        },
                    )
                # 重试用尽：**不再判死整轮**。线上 sess_af504f650fd04a21 就是这里
                # 把 27 回合、200 秒、2.45M input 全作废了，而且失败轮不续行，
                # 会话静默停了两小时。标记已经从正文洗掉，这轮按「没发出工具调用」
                # 收口：落到下面那条收尾路径，还能被悬空计划提醒救一次；救不回来
                # 就以 finish_reason=dangling 收尾（不是 failed），工作区与历史都留着。
                markup_exhausted = True

            if runtime is None or not calls:
                turn.items.extend(round_items)
                # 单轮预算已经用完：不要再开下一轮 goal round，交给循环顶部的闸门
                # 输出账单并结束（否则会白消耗一个 goal 轮次）。
                if (
                    runtime is not None
                    and self._budget_gate(turn, deployment, req, started) is not None
                ):
                    continue
                # 轮次收尾前把插话排空（DSH 的 turn-stopping：steer 可让轮次保持打开）。
                # 以前只有「有工具调用的下一轮」才取，next_step 插话会一直留在队列里
                # 跨轮复活——这条排空把它关掉。插话优先于 goal 续行。
                steering = self._take_steering(req)
                if steering is not None:
                    turn.items.extend(steering.items)
                    bound = _append_items(bound, [*_for_model(round_items), *steering.items])
                    turn.bound = bound
                    turn.pending_claim = steering.claim_id
                    continue
                # 「只回计划、不调工具」：模型把下一步写成一句以「：」结尾的预告就
                # 结束了本回合。线上真实退化（flash 类长上下文）：正文停在「再提交：」
                # 之后没有 tool_call，用户只能自己补一句「继续」。
                # 这里先催一次/两次，催不动才按 dangling 收尾（api.v1 决定要不要续）。
                dangling = (
                    runtime is not None
                    and turn.tool_calls > 0
                    and self._dangling_limits() > 0
                    and _looks_like_dangling_plan(assistant_text)
                )
                nudge = self._dangling_nudge(turn, assistant_text) if dangling else None
                if nudge is not None:
                    turn.dangling_nudges += 1
                    # 把这一轮刚生成的正文一并带进下一请求：只给工具结果 + 系统提醒，
                    # 模型会把自己刚才说过的话当成没说过，重新计划/重写一遍。
                    bound = _append_items(bound, [*_for_model(round_items), nudge])
                    turn.bound = bound
                    continue
                # 「做完了但没勾」：收尾前提醒一次，让模型自己把 todo 收干净。
                # 不接在 dangling 之前：悬空计划先催「去动手」，催完再谈收尾。
                todo_nudge = self._todo_close_nudge(turn, req, assistant_text)
                if todo_nudge is not None:
                    # 同上：带上这一轮的正文。否则模型看不到自己刚给出的结论，
                    # 收尾提醒会让它把整段结论再写一遍（线上 zos 开发环境检查会话）。
                    bound = _append_items(bound, [*_for_model(round_items), todo_nudge])
                    turn.bound = bound
                    continue
                if dangling or markup_exhausted:
                    turn.suspicious_end = True
                    await self._k.events.publish(
                        "turn.suspicious",
                        {
                            "request_id": req.id,
                            "trace_id": req.trace_id,
                            "conversation_id": req.conversation_id,
                            "round": round_no,
                            "reason": "markup" if markup_exhausted else "dangling",
                            "marker": markup if markup_exhausted else None,
                            "nudges": turn.dangling_nudges,
                            "tail": assistant_text[-120:],
                        },
                    )
                    # 收尾帧也标成 dangling：SSE 的 done 与 turn.end 口径一致，
                    # 客户端不用再去猜「stop 是答完了还是说到一半停了」。
                    yield StreamEvent(
                        type="end",
                        seq=next(seq),
                        request_id=req.id,
                        finish_reason="dangling",
                    )
                # 模型没有任何工具调用，本轮到此结束。goal 续行由 api.v1 在
                # turn.end 之后以「新的 user turn」形式调度（对齐 DSH 的
                # goal-round-driver），内核不再在同一 turn 里插续行。
                return

            phase = _ToolPhase()
            async for ev in self._tool_phase(
                bound, runtime, calls, req=req, seq=seq, phase=phase, round_no=round_no
            ):
                yield ev
            if phase.passthrough:
                # 这一轮归客户端：调用不进 turn.items，客户端自己执行、自己回填结果。
                turn.items.extend(item for item in round_items if item.type != "function_call")
                return
            turn.items.extend(round_items)
            turn.items.extend(phase.outputs)
            if phase.suspended:
                turn.suspended = True
                return
            if not phase.outputs:
                return
            self._merge_round_files(turn, phase)
            # 打转/抖动/只读长跑：只提醒，不收口（停不停交给单轮预算与用户）。
            nudge_item = self._stall_nudge(
                turn, text_chars=text_chars, calls=calls, phase=phase
            )
            await self._k.events.publish(
                "turn.progress",
                {
                    "request_id": req.id,
                    "conversation_id": req.conversation_id,
                    "round": turn.rounds,
                    "tool_calls": turn.tool_calls,
                    "written_files": len(turn.written_files),
                    "created_files": turn.created_files,
                    "compactions": turn.compactions,
                    "silent_rounds": turn.silent_rounds,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "input_tokens": turn.usage.input_tokens,
                    "output_tokens": turn.usage.output_tokens,
                },
            )
            # 下一轮模型要看到「助手这轮的正文与工具调用 + 工具结果」，用新请求承载，
            # 不就地改已经交给厂商的那个对象。重复调用只在下一请求里提醒，不落用户消息。
            round_tail = [*_for_model(round_items), *phase.outputs]
            if nudge_item is not None:
                # 无进展催办是系统消息：插话（steering）与重复调用提醒照常处理，
                # 不能因为它 continue 掉后面的步骤边界逻辑。
                round_tail.append(nudge_item)
            if turn.filler_nudge_pending:
                # 退化正文提醒必须排在工具结果之后：插在正文与 function_call 之间
                # 会打断 assistant(tool_calls) → tool 结果的配对。
                round_tail.append(_filler_nudge())
                turn.filler_nudge_pending = False
                turn.filler_nudged += 1
            bound = _append_items(bound, round_tail)
            steering = self._take_steering(req)
            if steering is not None:
                turn.items.extend(steering.items)
                bound = _append_items(bound, steering.items)
                turn.bound = bound
                turn.pending_claim = steering.claim_id
            reminders = _repeat_reminders(turn, calls)
            if reminders:
                bound = _append_items(
                    bound,
                    [
                        Item(
                            type="message",
                            role="system",
                            content=[ContentPart(type="text", text=note)],
                        )
                        for note in reminders
                    ],
                )
            turn.bound = bound

    # ---------- 流式 ----------

    async def stream(self, req: CanonicalRequest, rc: RequestContext) -> AsyncIterator[StreamEvent]:
        kernel = self._k
        seq = itertools.count(1)
        started = time.monotonic()
        state = _RunState()
        turn = _Turn()
        bound = req
        status = "completed"
        error: dict[str, Any] | None = None
        completed = False
        await kernel.events.publish(
            "request.started",
            {
                "request_id": req.id,
                "trace_id": req.trace_id,
                "client": rc.client,
                "endpoint": rc.endpoint,
                "conversation_id": req.conversation_id,
            },
        )
        await self._publish_turn_event("turn.start", req, alias=req.model, endpoint=rc.endpoint)
        try:
            async with kernel.gate.slot(req.conversation_id):
                await kernel.hooks.serial("on_request", rc=rc)
                transformed = await kernel.hooks.transform("on_llm_pre", req, req=req)
                if transformed is not DROP and transformed is not None:
                    bound = transformed
                deployment = await self._route(bound)
                self._check_reasoning_effort(bound, deployment)
                provider = self._provider_for(deployment)
                bound = bound.for_deployment(deployment)
                runtime = kernel.capabilities.get(TOOL_RUNTIME_CAPABILITY)
                # 图模式：会话已绑定图时，注入 graph 系统块 + 图控制工具；
                # 未绑定时逐字节走原有循环（退化保证）。
                graph_run = None
                controller = kernel.capabilities.get(GRAPH_CONTROLLER_CAPABILITY)
                if controller is not None:
                    graph_run = controller.bind(req)
                    if graph_run is not None:
                        bound = controller.prepare(bound, graph_run)
                rounds = self._run_rounds(
                    bound=bound,
                    provider=provider,
                    deployment=deployment,
                    runtime=runtime,
                    req=req,
                    state=state,
                    seq=seq,
                    started=started,
                    turn=turn,
                    resume=runtime is not None and bool(bound.metadata.get("tool_resume")),
                )
                try:
                    async for ev in rounds:
                        yield ev
                finally:
                    await rounds.aclose()
                    if turn.pending_claim:
                        # 轮次在下一步开始前就结束了（收尾、挂起、失败、取消）：
                        # 整批插话按领取顺序放回 next-turn 队首，不留「已领取未落定」。
                        self._release_steering(req, turn.pending_claim, "turn_ended")
                        turn.pending_claim = None
                completed = True
        except GatewayError as err:
            status, error = "failed", err.to_dict(req.id)["error"]
            await kernel.hooks.serial("on_error", rc=rc, err=err)
            for ev in self._error_events(err, seq, req.id):
                yield ev
        except (GeneratorExit, asyncio.CancelledError):
            status = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001
            err = UpstreamError(f"模型调用失败：{exc}")
            status, error = "failed", err.to_dict(req.id)["error"]
            await kernel.hooks.serial("on_error", rc=rc, err=err)
            for ev in self._error_events(err, seq, req.id):
                yield ev
        finally:
            if status == "cancelled" and req.conversation_id and req.metadata.get("goal_round"):
                # 用户中断了正在进行的 goal round：暂停 goal（对齐 DSH 的 cancel → pause）。
                # 普通轮次里的断线不暂停，避免一次网络抖动把 goal 停掉。
                agent_state = kernel.capabilities.get("agent_state")
                pause_goal = getattr(agent_state, "pause_on_cancel", None)
                if callable(pause_goal):
                    with contextlib.suppress(Exception):
                        pause_goal(req.conversation_id)
            final_bound = turn.bound or bound
            deployment = final_bound.deployment
            finish_reason = state.finish_reason
            if turn.suspended:
                finish_reason = "tool_calls"
            elif turn.suspicious_end and status == "completed":
                # 模型停在「：」后面、没有任何工具调用：这一轮不是「答完了」，
                # 而是「说要做却没做」。单独一个 finish_reason 让上层（api.v1
                # 的续行决策、前端提示）能认出这种收尾。
                finish_reason = "dangling"
            resp = CanonicalResponse(
                request_id=req.id,
                trace_id=req.trace_id,
                conversation_id=req.conversation_id,
                alias=req.model or None,
                provider=deployment.provider if deployment else None,
                model=deployment.model if deployment else None,
                # 失败的一轮也要带上已经产生的条目：那些正文、工具调用与工具结果
                # 都是真的发生过的事（文件也真的改了），清空等于把用户这一轮的工作
                # 从记录里抹掉——界面上的「本轮产出」也跟着空了（线上真实案例：
                # 一轮跑了 172 圈、改了 4 个文件，撞上厂商预算上限失败后，
                # 会话里只剩一句报错，改过的文件一个都看不到）。
                # 轮次级的失败原因由 api.v1 另外落一条标记消息，不靠条目本身。
                items=turn.items,
                usage=turn.usage,
                finish_reason=finish_reason or (None if completed else status),
                status=status,  # type: ignore[arg-type]
                ttft_ms=state.ttft_ms,
                latency_ms=int((time.monotonic() - started) * 1000),
                error=error,
            )
            if completed:
                await self._finalize(final_bound, resp, rc)
            else:
                # 取消或失败时用后台任务收尾，保证"已产生的 token 照常记账"
                kernel.track(asyncio.create_task(self._finalize(final_bound, resp, rc)))
            # 轨迹：一轮结束（取消时也尽量留痕，失败不影响主流程）
            turn_end = self._publish_turn_event(
                "turn.end",
                req,
                status=status,
                duration_ms=int((time.monotonic() - started) * 1000),
                rounds=turn.rounds,
                suspended=turn.suspended,
                suspicious_end=turn.suspicious_end,
                dangling_nudges=turn.dangling_nudges,
                markup_retries=turn.markup_retries,
                usage=turn.usage.model_dump(),
                finish_reason=finish_reason,
                # 失败原因跟着 turn.end 一起走：网关据此决定要不要续行
                # （`tool_call_markup` 这类格式问题不该让会话静默停在原地）。
                error=error,
            )
            with contextlib.suppress(BaseException):
                # 取消路径上 await 可能立刻被再次打断；轨迹事件缺席时 api.v1 会补一条
                await turn_end

    # ---------- 非流式 ----------

    async def complete(self, req: CanonicalRequest, rc: RequestContext) -> CanonicalResponse:
        kernel = self._k
        started = time.monotonic()
        bound = req
        resp: CanonicalResponse | None = None
        await kernel.events.publish(
            "request.started",
            {
                "request_id": req.id,
                "trace_id": req.trace_id,
                "client": rc.client,
                "endpoint": rc.endpoint,
            },
        )
        try:
            async with kernel.gate.slot(req.conversation_id):
                await kernel.hooks.serial("on_request", rc=rc)
                transformed = await kernel.hooks.transform("on_llm_pre", req, req=req)
                if transformed is not DROP and transformed is not None:
                    bound = transformed
                deployment = await self._route(bound)
                self._check_reasoning_effort(bound, deployment)
                provider = self._provider_for(deployment)
                bound = bound.for_deployment(deployment)
                # 图模式（非流式）：至少把 graph 块注入，让模型看到图态。
                controller = kernel.capabilities.get(GRAPH_CONTROLLER_CAPABILITY)
                if controller is not None:
                    graph_run = controller.bind(req)
                    if graph_run is not None:
                        bound = controller.prepare(bound, graph_run)
                # 上下文压缩：压力触发（预估快满了就压）。压缩结果留痕，不进模型。
                compaction = await self._compact(bound, deployment, trigger="pressure")
                if compaction is not None and compaction.compacted:
                    bound = compaction.request
                await self._publish_compaction(bound, compaction)
                await self._publish_bound(bound, req)
                self._check_tool_consistency(bound)
                try:
                    result = await provider.complete(bound)
                except GatewayError as err:
                    # 上游说上下文装不下：压缩得更狠一点再试。
                    if not self._is_context_overflow(err):
                        raise
                    for attempt in range(self._OVERFLOW_MAX_ATTEMPTS):
                        retry = await self._compact(bound, deployment, trigger="context-overflow")
                        if retry is None or not retry.compacted:
                            raise
                        bound = retry.request
                        await self._publish_compaction(bound, retry)
                        await self._publish_bound(bound, req)
                        self._check_tool_consistency(bound)
                        try:
                            result = await provider.complete(bound)
                            break
                        except GatewayError as retry_err:
                            if not self._is_context_overflow(retry_err):
                                raise
                            if attempt == self._OVERFLOW_MAX_ATTEMPTS - 1:
                                raise
                resp = result.model_copy(
                    update={
                        "request_id": req.id,
                        "trace_id": req.trace_id,
                        "conversation_id": req.conversation_id,
                        "alias": req.model or None,
                        "provider": deployment.provider,
                        "model": deployment.model,
                        "status": "completed",
                        "latency_ms": int((time.monotonic() - started) * 1000),
                    }
                )
        except GatewayError as err:
            await kernel.hooks.serial("on_error", rc=rc, err=err)
            resp = self._failed_response(req, err, started)
        except Exception as exc:  # noqa: BLE001
            err = UpstreamError(f"模型调用失败：{exc}")
            await kernel.hooks.serial("on_error", rc=rc, err=err)
            resp = self._failed_response(req, err, started)
        await self._finalize(bound, resp, rc)
        return resp

    @staticmethod
    def _failed_response(
        req: CanonicalRequest, err: GatewayError, started: float
    ) -> CanonicalResponse:
        return CanonicalResponse(
            request_id=req.id,
            trace_id=req.trace_id,
            conversation_id=req.conversation_id,
            alias=req.model or None,
            status="failed",
            error=err.to_dict(req.id)["error"],
            latency_ms=int((time.monotonic() - started) * 1000),
        )

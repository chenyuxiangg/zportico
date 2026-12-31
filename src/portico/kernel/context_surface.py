"""持久上下文视图（persistent surface）：checkpoint 的契约与纯函数。

设计见 `docs/context-management-refactor.html` §4–§5。这里只放**不碰数据库、
不碰模型**的部分：checkpoint 的 8 段结构校验、facts 的确定性渲染与播种、
跨 turn 锚点的 seq 选择，以及「cutoff 必须落在工具调用配对边界」的修正。

数据库读写与事务在 `plugins/api_v1/portico_api_v1_store.py`；生成摘要在
`plugins/context_compaction`。把契约单独放内核模块，是为了这三层能各自单测，
也避免插件之间互相 import。
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

#: checkpoint 的 8 个固定章节，顺序与名字都不许改（校验器按它拒收）。
CHECKPOINT_SECTIONS: tuple[str, ...] = (
    "Primary Request and Intent",
    "Key Technical Concepts",
    "Files and Code",
    "Errors and Fixes",
    "Pending Jobs",
    "Current Work",
    "Next Step",
    "Critical Context",
)

#: 每段的字符预算（§5.3.1），合计 6,000。
CHECKPOINT_SECTION_CAPS: dict[str, int] = {
    "Primary Request and Intent": 900,
    "Key Technical Concepts": 400,
    "Files and Code": 1200,
    "Errors and Fixes": 800,
    "Pending Jobs": 600,
    "Current Work": 600,
    "Next Step": 200,
    "Critical Context": 1300,
}

#: checkpoint 总字符上限；与旧配置 `checkpoint_max_chars` 默认值一致。
CHECKPOINT_TOTAL_CAP = 6000

#: facts 的 kind 白名单（§5.4）。
FACT_KINDS: tuple[str, ...] = (
    "goal",
    "constraint",
    "decision",
    "file",
    "failure",
    "next_step",
)

#: 渲染顺序固定，保证同一 revision 内逐字节稳定（缓存前提）。
FACT_RENDER_ORDER: tuple[str, ...] = FACT_KINDS

#: facts 总预算（§5.4.1）：48 条 / 6,000 字，单条 ≤200 字。
FACTS_MAX_ITEMS = 48
FACTS_MAX_CHARS = 6000
FACT_MAX_CHARS = 200

#: `render_facts` 的格式版本；改渲染格式必须 +1。
FACTS_FORMAT_VERSION = 1

_TRUNCATION_MARKERS = (
    "（内容已被压缩截断）",
    "…（其余章节因摘要长度上限被省略）",
)

_FENCE_RE = re.compile(r"```.*?```", re.S)


class CheckpointInvalid(ValueError):
    """checkpoint 结构/facts 不合法（可重试一次，仍失败则拒绝推进）。"""


def _strip_fences(text: str) -> str:
    """剔除围栏代码块：摘要里贴的 Markdown `## ` 标题不能被当成新段。"""
    return _FENCE_RE.sub("", text or "")


def split_sections(summary_md: str) -> list[tuple[str, str]]:
    """按 `## ` 标题切段，返回 `[(段名, 正文), ...]`（保持出现顺序）。"""
    text = _strip_fences(summary_md)
    matches = list(re.finditer(r"(?m)^##[ \t]+(.+?)[ \t]*$", text))
    sections: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        name = match.group(1).strip()
        body = text[match.end() : end].strip()
        sections.append((name, body))
    return sections


def section_text(summary_md: str, name: str) -> str:
    """取一个章节的正文；不存在返回空串。"""
    for section_name, body in split_sections(summary_md):
        if section_name == name:
            return body
    return ""


def _first_sentence(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = max(text.rfind("。", 0, limit), text.rfind(". ", 0, limit))
    if cut < limit // 2:
        cut = max(0, limit - 1)
    return text[:cut].rstrip() + "…"


def validate_checkpoint(
    summary_md: str,
    *,
    section_caps: Mapping[str, int] | None = None,
    total_cap: int | None = CHECKPOINT_TOTAL_CAP,
) -> list[str]:
    """校验 8 段结构；返回错误列表（空表示通过）。

    只做 P1 的「基本版」：段名/顺序/必填/截断标记与长度上限。facts 的
    evidence 校验在 `validate_facts`，由调用方按 evidence range 提供消息字典。
    """
    errors: list[str] = []
    sections = split_sections(summary_md)
    names = [name for name, _ in sections]
    if names != list(CHECKPOINT_SECTIONS):
        missing = [name for name in CHECKPOINT_SECTIONS if name not in names]
        extra = [name for name in names if name not in CHECKPOINT_SECTIONS]
        if missing:
            errors.append(f"缺少固定章节：{', '.join(missing)}")
        if extra:
            errors.append(f"出现未知章节：{', '.join(extra)}")
        if not missing and not extra:
            errors.append("章节顺序不符")
    primary = section_text(summary_md, CHECKPOINT_SECTIONS[0]).strip().strip("-").strip()
    if not primary or primary == "(none)":
        errors.append("主目标为空或为 (none)")
    if any(marker in primary for marker in _TRUNCATION_MARKERS):
        errors.append("主目标含截断标记")
    next_step = section_text(summary_md, "Next Step").strip()
    if not next_step:
        errors.append("Next Step 为空")
    if total_cap is not None and len(summary_md) > total_cap:
        errors.append(f"摘要总长 {len(summary_md)} 超过上限 {total_cap}")
    caps = CHECKPOINT_SECTION_CAPS if section_caps is None else section_caps
    for name, body in sections:
        cap = caps.get(name)
        if cap is not None and len(body) > cap:
            errors.append(f"章节 {name} 长度 {len(body)} 超过预算 {cap}")
    return errors


def clip_to_section_caps(summary_md: str, *, caps: Mapping[str, int] | None = None) -> str:
    """按段预算裁剪：先截尾可空段，Primary 只精简、不删除。

    P1 只在超预算时做保守裁剪（保留段头与首句），不追求完美重写；P2 的
    模型重试与段内处置留在这里的扩展点。
    """
    caps = CHECKPOINT_SECTION_CAPS if caps is None else caps
    sections = split_sections(summary_md)
    if not sections:
        return summary_md
    out: list[str] = []
    for name, body in sections:
        cap = caps.get(name, CHECKPOINT_TOTAL_CAP)
        if len(body) > cap:
            if name == CHECKPOINT_SECTIONS[0]:
                body = _first_sentence(body, cap)
            else:
                body = body[: max(0, cap - 1)].rstrip() + "…"
        out.append(f"## {name}\n{body}".strip())
    return "\n\n".join(out)


def normalize_facts(raw: Any) -> list[dict[str, Any]]:
    """把任意来源的 facts 变成规范列表：过滤非法 kind、裁长、去重 id。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except (TypeError, ValueError):
            return []
    if not isinstance(raw, list):
        return []
    facts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip()
        text = " ".join(str(item.get("text") or "").split())
        if kind not in FACT_KINDS or not text:
            continue
        ident = str(item.get("id") or f"f-{index + 1:03d}")
        if ident in seen:
            ident = f"{ident}-{index + 1}"
        seen.add(ident)
        fact: dict[str, Any] = {
            "id": ident,
            "kind": kind,
            "text": text[:FACT_MAX_CHARS],
            "evidence_seqs": [
                int(seq)
                for seq in (item.get("evidence_seqs") or [])
                if isinstance(seq, (int, str)) and str(seq).isdigit() and int(seq) > 0
            ],
        }
        status = item.get("status")
        if status:
            fact["status"] = str(status)[:40]
        reason = item.get("reason")
        if reason:
            fact["reason"] = str(reason)[:200]
        facts.append(fact)
    return facts


def facts_chars(facts: Sequence[Mapping[str, Any]]) -> int:
    return sum(len(str(fact.get("text") or "")) for fact in facts)


def render_facts(facts: Sequence[Mapping[str, Any]]) -> str:
    """确定性渲染 facts 块（goal → constraint → decision → file → failure → next_step）。

    输出不能含 `## ` 标题：校验器按 `## ` 数 8 段，多一个标题就会把段数算成 9。
    """
    lines: list[str] = ["<facts>"]
    for kind in FACT_RENDER_ORDER:
        for fact in facts:
            if fact.get("kind") != kind:
                continue
            text = " ".join(str(fact.get("text") or "").split())
            if not text:
                continue
            status = str(fact.get("status") or "").strip()
            if status and status not in ("active", "open"):
                text = f"{text}（{status}）"
            lines.append(f"{kind}: {text}")
    lines.append("</facts>")
    return "\n".join(lines)


def validate_facts(
    facts: Sequence[Mapping[str, Any]],
    *,
    evidence_from: int,
    evidence_through: int,
    messages: Mapping[int, Mapping[str, Any]],
) -> list[str]:
    """证据校验（基本版）：seq 存在且在 (evidence_from, evidence_through] 内。

    内容级 quote/support 校验在 P2 接入；P1 先把「越界引用」拦住。
    """
    errors: list[str] = []
    if len(facts) > FACTS_MAX_ITEMS:
        errors.append(f"facts 条数 {len(facts)} 超过上限 {FACTS_MAX_ITEMS}")
    if facts_chars(facts) > FACTS_MAX_CHARS:
        errors.append(f"facts 总字数 {facts_chars(facts)} 超过上限 {FACTS_MAX_CHARS}")
    for fact in facts:
        kind = fact.get("kind")
        seqs = list(fact.get("evidence_seqs") or [])
        if kind in ("goal", "constraint") and not seqs:
            errors.append(f"{fact.get('id')}: {kind} 缺少 evidence")
        for seq in seqs:
            if not (evidence_from < int(seq) <= evidence_through):
                errors.append(f"{fact.get('id')}: seq {seq} 越出证据区间")
            elif int(seq) not in messages:
                errors.append(f"{fact.get('id')}: seq {seq} 不存在")
    return errors


def seed_facts(
    *,
    objective: str | None,
    todos: Iterable[Any] = (),
    decisions: Iterable[str] = (),
    changed_paths: Iterable[str] = (),
    previous: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """从持久状态播种 facts（P1 shadow）：goal / file / decision / next_step。

    模型不参与 P1 的 facts 生成；先把「目标、在改文件、决策、下一步」这些
    确定性来源落库，P2 再让模型对它们做 keep/update/drop。
    """
    facts: list[dict[str, Any]] = []
    counter = 0

    def add(kind: str, text: str, status: str | None = None) -> None:
        nonlocal counter
        text = " ".join(str(text or "").split())
        if not text or kind not in FACT_KINDS:
            return
        counter += 1
        fact: dict[str, Any] = {
            "id": f"f-{counter:03d}",
            "kind": kind,
            "text": text[:FACT_MAX_CHARS],
            "evidence_seqs": [],
        }
        if status:
            fact["status"] = status
        facts.append(fact)

    # 目标：只取短陈述；完整原文由锚点逐字保存。
    if objective:
        add("goal", _first_sentence(objective, FACT_MAX_CHARS), "active")
    for path in changed_paths:
        add("file", str(path), "在改")
    for text in decisions:
        add("decision", _first_sentence(str(text), FACT_MAX_CHARS))
    in_progress = None
    for todo in todos:
        status = str(getattr(todo, "status", "") or "")
        if status == "in_progress":
            in_progress = todo
            break
    if in_progress is not None:
        add("next_step", str(getattr(in_progress, "content", "") or ""))
    if not facts:
        # 上一版可以承接（同 kind 的短陈述）；P1 先保持确定性播种。
        return []
    return normalize_facts(facts)


def item_seq(item: Any) -> int | None:
    """条目上携带的 messages.seq（由 store 回放时写进 vendor.portico.seq）。"""
    vendor = getattr(item, "vendor", None) or {}
    if not isinstance(vendor, dict):
        return None
    value = vendor.get("portico.seq")
    try:
        seq = int(value)
    except (TypeError, ValueError):
        return None
    return seq if seq > 0 else None


def anchor_seqs(items: Sequence[Any]) -> dict[str, int | None]:
    """从条目里选 objective（首条用户消息）与 last_user（最近一条用户指令）的 seq。

    checkpoint 与 `portico.kind=objective` 互斥：前者是可替换摘要，后者是逐字目标。
    """
    objective_seq: int | None = None
    last_user_seq: int | None = None
    for item in items:
        kind = (getattr(item, "vendor", None) or {}).get("portico.kind")
        if kind in ("compaction_checkpoint", "context_checkpoint"):
            continue
        if getattr(item, "type", None) != "message" or getattr(item, "role", None) != "user":
            continue
        if not str(getattr(item, "text", lambda: "")() or "").strip():
            continue
        seq = item_seq(item)
        if seq is None:
            continue
        if objective_seq is None or kind == "objective":
            objective_seq = seq
        last_user_seq = seq
    return {"objective_seq": objective_seq, "last_user_seq": last_user_seq}


def adjust_cutoff_for_pairs(items: Sequence[Any], cutoff: int) -> int:
    """把 cutoff 下移到工具调用配对边界（左开右闭：history 取 seq > cutoff）。

    若某个配对一条在 cutoff 之上、一条在之下，就把 cutoff 降到配对里较小的
    seq 前一位，让两条一起进 history。重复到稳定为止。
    """
    seq_by_item = {seq: item for item in items if (seq := item_seq(item)) is not None}
    call_seqs: dict[str, int] = {}
    output_seqs: dict[str, int] = {}
    for seq, item in seq_by_item.items():
        call_id = getattr(item, "call_id", None)
        if not call_id:
            continue
        if getattr(item, "type", None) == "function_call":
            call_seqs[call_id] = seq
        elif getattr(item, "type", None) == "function_call_output":
            output_seqs[call_id] = seq
    for _ in range(len(seq_by_item) + 1):
        changed = False
        for call_id, call_seq in call_seqs.items():
            output_seq = output_seqs.get(call_id)
            if output_seq is None:
                continue
            if (call_seq <= cutoff) != (output_seq <= cutoff):
                cutoff = min(call_seq, output_seq) - 1
                changed = True
        if not changed:
            break
    return max(0, cutoff)


def checkpoint_payload(
    *,
    summary_md: str,
    facts: Sequence[Mapping[str, Any]] = (),
    facts_enabled: bool = False,
    preamble: str = "",
    handles_text: str = "",
) -> str:
    """拼一条 checkpoint 消息的正文：preamble + facts（可选）+ 8 段 + 句柄。"""
    parts: list[str] = []
    if facts_enabled and facts:
        parts.append(render_facts(facts))
    if summary_md:
        parts.append(f"<compacted-summary>\n{summary_md}\n</compacted-summary>")
    if handles_text:
        parts.append(handles_text)
    body = "\n\n".join(parts)
    return f"{preamble}\n\n{body}".strip() if preamble else body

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


_FACTS_JSON_RE = re.compile(r"<facts-json>\s*(.*?)\s*</facts-json>", re.S | re.I)


def extract_facts_block(summary_md: str) -> tuple[str, list[dict[str, Any]]]:
    """从模型输出里拆出 `<facts-json>` 块；返回 `(去掉块的摘要, 事实列表)`。

    模型只做 keep/update/drop：块结构是
    `[{"kind": ..., "text": ..., "quote": ..., "action": "keep|drop", "reason": ...}]`。
    `quote` 是原文逐字摘录，由调用方解析成 evidence_seqs。解析失败只丢块，
    不影响 8 段摘要本身。
    """
    match = _FACTS_JSON_RE.search(summary_md or "")
    if match is None:
        return summary_md, []
    cleaned = (summary_md[: match.start()] + summary_md[match.end() :]).strip()
    try:
        raw = json.loads(match.group(1))
    except (TypeError, ValueError):
        return cleaned, []
    facts: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return cleaned, []
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip()
        text = " ".join(str(item.get("text") or "").split())
        if kind not in FACT_KINDS or kind == "goal" or not text:
            continue
        fact: dict[str, Any] = {"kind": kind, "text": text[:FACT_MAX_CHARS]}
        action = str(item.get("action") or "keep").strip().lower()
        if action in ("keep", "update", "drop"):
            fact["action"] = action
        quote = " ".join(str(item.get("quote") or "").split())
        if quote:
            fact["quote"] = quote[:500]
        reason = " ".join(str(item.get("reason") or "").split())
        if reason:
            fact["reason"] = reason[:200]
        facts.append(fact)
    return cleaned, facts


def resolve_fact_quotes(
    facts: Sequence[Mapping[str, Any]],
    messages: Mapping[int, str],
) -> list[dict[str, Any]]:
    """把模型给的逐字 quote 解析成 messages.seq。

    quote 少于 8 个字符、或原文里找不到时留空（constraint/goal 没有证据会被
    拒收；decision/file/failure 允许无证据）。
    """
    resolved: list[dict[str, Any]] = []
    normalized = {seq: " ".join(str(text).split()) for seq, text in messages.items()}
    for fact in facts:
        entry = dict(fact)
        quote = str(entry.get("quote") or "")
        if len(quote) >= 8:
            for seq, text in normalized.items():
                if quote in text:
                    entry["evidence_seqs"] = [int(seq)]
                    break
        resolved.append(entry)
    return resolved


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



#: 每个 kind 的条数上限（§5.4.1）。
FACT_KIND_CAPS: dict[str, int] = {
    "goal": 3,
    "constraint": 8,
    "decision": 12,
    "file": 15,
    "failure": 9,
    "next_step": 1,
}


def _fact_key(fact: Mapping[str, Any]) -> tuple[str, str]:
    """去重键：goal/constraint 按全文；file 按路径；其余按前 80 字主题。"""
    kind = str(fact.get("kind") or "")
    text = " ".join(str(fact.get("text") or "").split())
    if kind in ("goal", "constraint"):
        return kind, text
    if kind == "file":
        path = text.split("（", 1)[0].strip()
        return kind, path
    if kind == "next_step":
        return kind, "next_step"
    return kind, text[:80]


def merge_facts(
    previous: Sequence[Mapping[str, Any]],
    incoming: Sequence[Mapping[str, Any]],
    *,
    max_items: int = FACTS_MAX_ITEMS,
    max_chars: int = FACTS_MAX_CHARS,
    fact_max_chars: int = FACT_MAX_CHARS,
) -> list[dict[str, Any]]:
    """跨压缩代合并 facts：更新同主题、保留 goal/constraint、按预算淘汰。

    模型（P2 起）只对 seed 做 keep/update/drop；这里做确定性合并与淘汰，
    保证「目标/约束不丢、下一步只留最新、重复文件不膨胀」。
    """
    prev = normalize_facts(previous)
    inc = normalize_facts(incoming)
    merged: list[dict[str, Any]] = []
    index: dict[tuple[str, str], int] = {}

    def put(fact: dict[str, Any]) -> None:
        key = _fact_key(fact)
        existing = index.get(key)
        if existing is None:
            index[key] = len(merged)
            merged.append(fact)
            return
        old = merged[existing]
        # 新条目覆盖旧条目；goal 冲突时旧条目标「已过期」留档（不删证据）。
        if fact["kind"] == "goal" and old.get("text") != fact["text"]:
            archived = {**old, "status": "已过期"}
            merged[existing] = archived
            merged.append(fact)
            index[key] = len(merged) - 1
            return
        merged[existing] = {**old, **fact}

    for fact in prev:
        if fact["kind"] == "next_step":
            continue
        put(fact)
    for fact in inc:
        if fact["kind"] == "goal":
            # 目标变更：旧 goal 标「已过期」留档（不删证据），新 goal 生效。
            for existing in merged:
                if (
                    existing.get("kind") == "goal"
                    and existing.get("text") != fact["text"]
                ):
                    existing["status"] = "已过期"
        put(fact)
    # next_step 只留最新一条。
    next_steps = [fact for fact in inc if fact["kind"] == "next_step"]
    if not next_steps:
        next_steps = [fact for fact in prev if fact["kind"] == "next_step"][-1:]
    merged = [fact for fact in merged if fact["kind"] != "next_step"] + next_steps[-1:]
    for fact in merged:
        fact["text"] = str(fact.get("text") or "")[:fact_max_chars]
    return _fit_fact_budget(merged, max_items=max_items, max_chars=max_chars)


def _fit_fact_budget(
    facts: list[dict[str, Any]],
    *,
    max_items: int = FACTS_MAX_ITEMS,
    max_chars: int = FACTS_MAX_CHARS,
) -> list[dict[str, Any]]:
    """按 kind 上限、48 条 / 6,000 字 / 单条 200 字收敛，优先淘汰可恢复的。"""
    per_kind: dict[str, int] = {kind: 0 for kind in FACT_KINDS}
    kept: list[dict[str, Any]] = []
    # 先按 kind 从新到旧收，保证最新条目优先。
    for fact in reversed(facts):
        kind = fact["kind"]
        if per_kind[kind] >= FACT_KIND_CAPS.get(kind, FACTS_MAX_ITEMS):
            continue
        per_kind[kind] += 1
        kept.append(fact)
    kept.reverse()

    def protected(fact: Mapping[str, Any]) -> bool:
        return fact["kind"] in ("goal", "constraint", "next_step")

    # 总量超限：先淘汰已过期的 goal、已解决的 failure，再淘汰最旧的
    # decision/file/failure；goal/constraint/next_step 永不淘汰。
    def overflow() -> bool:
        return len(kept) > max_items or facts_chars(kept) > max_chars

    if overflow():
        order = {"已过期": 0, "已解决": 1, "索引": 2}
        candidates = [fact for fact in kept if not protected(fact)]
        candidates.sort(key=lambda fact: (order.get(str(fact.get("status") or ""), 3), 0))
        for fact in list(candidates):
            if not overflow():
                break
            kept.remove(fact)
    # 仍超（goal/constraint 太多）：给可恢复条目降级成索引，而不是静默丢。
    if overflow():
        for fact in kept:
            if not overflow():
                break
            if fact["kind"] in ("decision", "file", "failure") and fact.get("status") != "索引":
                fact["status"] = "索引"
                fact["text"] = fact["text"][:60]
    return kept


def fit_summary(
    summary_md: str,
    *,
    caps: Mapping[str, int] | None = None,
    total_cap: int = CHECKPOINT_TOTAL_CAP,
) -> tuple[str, list[str]]:
    """把超出段预算的摘要裁到上限内，返回 `(摘要, 处置记录)`。

    P2 的确定性处置：Primary 只精简首句、其余段截尾；总长仍超则按方案顺序
    丢可恢复段。模型重试留给调用方（拿到 errors 后可重生成一次）。
    """
    records: list[str] = []
    fitted = clip_to_section_caps(summary_md, caps=caps)
    if fitted != summary_md:
        records.append("section-cap")
    if len(fitted) > total_cap:
        order = (
            "Key Technical Concepts",
            "Current Work",
            "Pending Jobs",
            "Errors and Fixes",
            "Files and Code",
            "Critical Context",
        )
        sections = dict(split_sections(fitted))
        for name in order:
            if len(fitted) <= total_cap:
                break
            if name in sections and sections[name] not in ("", "(none)"):
                sections[name] = "(none)"
                records.append(f"dropped:{name}")
                fitted = "\n\n".join(
                    f"## {section}\n{sections.get(section, '(none)')}"
                    for section in CHECKPOINT_SECTIONS
                )
    return fitted, records


def validate_evidence(
    facts: Sequence[Mapping[str, Any]],
    *,
    evidence_from: int,
    evidence_through: int,
    messages: Mapping[int, str],
) -> list[str]:
    """引文/支撑校验（§6.6）：quote 要求逐字重合，support 要求关键标识出现。

    `messages` 是 `seq -> 原文`。goal/constraint 校验失败返回错误（拒收整份）；
    decision/file/failure 支撑不足只降级为索引，不拒收。
    """
    errors: list[str] = []
    for fact in facts:
        kind = str(fact.get("kind"))
        seqs = [int(seq) for seq in (fact.get("evidence_seqs") or [])]
        if kind in ("goal", "constraint") and not seqs:
            errors.append(f"{fact.get('id')}: {kind} 缺少 evidence")
            continue
        if not seqs:
            continue
        texts = []
        for seq in seqs:
            if not (evidence_from < seq <= evidence_through) or seq not in messages:
                errors.append(f"{fact.get('id')}: seq {seq} 越出证据区间或不存在")
                continue
            texts.append(messages[seq])
        if not texts:
            continue
        body = " ".join(" ".join(texts).split())
        text = str(fact.get("text") or "")
        if kind in ("goal", "constraint"):
            probe = text[:20] if len(text) >= 20 else text
            if probe and probe not in body:
                errors.append(f"{fact.get('id')}: {kind} 引文与被引消息不重合")
        elif kind in ("decision", "file", "failure"):
            identifiers = re.findall(r"[A-Za-z0-9_./-]{4,}|\d+", text)
            if identifiers and not any(ident in body for ident in identifiers):
                fact["status"] = "索引"
    return errors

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

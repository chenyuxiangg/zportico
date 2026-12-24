#!/usr/bin/env python3
"""离线回放：拿一条真实会话的条目序列，看压缩会不会把「正在改的文件」压掉。

不调模型、不写库：只用内核的热度/选择/去重函数，按 `pressure → target` 的
节奏反复压，统计压了多少次、钉住了多少、热目标还在不在。

用法（仓库根）：

    # 从线上库直接读（只读，建议先 scp 一份到本地再跑）
    PYTHONPATH=src .venv/bin/python scripts/replay-compaction.py \
        --db /tmp/api_v1.db --turn sess_xxx:req_yyy

    # 或者从会话消息的 JSONL（每行一条 messages 记录）回放
    PYTHONPATH=src .venv/bin/python scripts/replay-compaction.py \
        --jsonl /tmp/fee_msgs.jsonl --turn sess_xxx:req_yyy

    # 对照组：关掉热度，回到「只保最近窗口」
    PYTHONPATH=src .venv/bin/python scripts/replay-compaction.py ... --mode tail

判读：`hot kept` 是「每次压缩后，热目标文件最新一次读取是否还在上下文里」。
它掉到 0 就说明模型失去了可编辑的原文——BG 事故（342 回合 0 次写）的形状。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import dataclass, field

from portico.kernel.compaction import (
    estimate_item_tokens,
    select_keep_set,
    select_keep_slice,
)
from portico.kernel.heat import (
    HeatConfig,
    compute_heat,
    dedup_repeated_reads,
    pin_indexes,
)
from portico.kernel.types import ContentPart, Item

DEFAULT_WINDOW = 131_072
DEFAULT_PRESSURE = 0.75
DEFAULT_TARGET = 0.60


# ---------------------------------------------------------------- 读入


def _item_from_row(row: dict) -> Item | None:
    kind = row.get("item_type") or "message"
    if kind == "reasoning":
        return None
    try:
        content = json.loads(row.get("content_json") or "[]")
    except json.JSONDecodeError:
        content = []
    parts: list[ContentPart] = []
    for raw in content if isinstance(content, list) else []:
        if not isinstance(raw, dict):
            continue
        part = ContentPart(
            type=raw.get("type") or "text",
            text=raw.get("text"),
            url=raw.get("url"),
            data=raw.get("data"),
            mime_type=raw.get("mime_type"),
        )
        parts.append(part)
    try:
        meta = json.loads(row.get("meta_json") or "{}")
    except json.JSONDecodeError:
        meta = {}
    if kind == "function_call":
        return Item(
            type="function_call",
            call_id=meta.get("call_id"),
            name=meta.get("name"),
            arguments=meta.get("arguments") if isinstance(meta.get("arguments"), dict) else None,
            content=parts,
        )
    if kind == "function_call_output":
        return Item(type="function_call_output", call_id=meta.get("call_id"), content=parts)
    role = row.get("role")
    if role not in ("user", "assistant", "system", "tool"):
        return None
    return Item(type="message", role=role, content=parts)


def load_items(args: argparse.Namespace) -> list[Item]:
    rows: list[dict] = []
    if args.jsonl:
        with open(args.jsonl, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                if args.turn and row.get("turn_id") != args.turn:
                    continue
                rows.append(row)
        rows.sort(key=lambda row: row.get("seq") or 0)
    else:
        conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        query = (
            "select seq, turn_id, item_type, role, status, content_json, meta_json "
            "from messages where turn_id = ? order by seq"
        )
        rows = [dict(row) for row in conn.execute(query, (args.turn,))]
        conn.close()
    items = [_item_from_row(row) for row in rows]
    return [item for item in items if item is not None]


# ---------------------------------------------------------------- 回放


@dataclass
class Report:
    compactions: int = 0
    pins: int = 0
    dedup: int = 0
    hot_checks: int = 0
    hot_kept: int = 0
    recent_checks: int = 0
    recent_kept: int = 0
    kept_tokens: list[int] = field(default_factory=list)
    detail: list[str] = field(default_factory=list)

    @property
    def hot_rate(self) -> float:
        return self.hot_kept / self.hot_checks if self.hot_checks else 0.0

    @property
    def recent_rate(self) -> float:
        return self.recent_kept / self.recent_checks if self.recent_checks else 0.0


def _target_path(items: list[Item]) -> str | None:
    """热目标：本轮被 edit/write 最多的路径；没有写操作就取读得最多的路径。"""
    from portico.kernel.heat import tool_target

    edits: dict[str, int] = {}
    reads: dict[str, int] = {}
    for item in items:
        if item.type != "function_call":
            continue
        target = tool_target(item.name, item.arguments)
        if target is None:
            continue
        if (item.name or "") in ("edit", "write"):
            edits[target.path] = edits.get(target.path, 0) + 1
        elif (item.name or "") == "read":
            reads[target.path] = reads.get(target.path, 0) + 1
    pool = edits or reads
    if not pool:
        return None
    return max(pool, key=lambda path: pool[path])


def _call_paths(items: list[Item]) -> dict[str, str]:
    """call_id → 目标路径（一次算好，避免在回放循环里反复配对）。"""
    from portico.kernel.heat import tool_target

    mapping: dict[str, str] = {}
    for item in items:
        if item.type != "function_call" or not item.call_id:
            continue
        target = tool_target(item.name, item.arguments)
        if target is not None:
            mapping[item.call_id] = target.path
    return mapping


def _latest_result_for(items: list[Item], path: str, call_paths: dict[str, str]) -> int | None:
    latest = None
    for index, item in enumerate(items):
        if item.type != "function_call_output" or not item.call_id:
            continue
        if call_paths.get(item.call_id) == path:
            latest = index
    return latest


def replay(
    items: list[Item],
    *,
    window: int,
    pressure: float,
    target: float,
    pin_ratio: float,
    heat: bool,
    tau: int,
) -> Report:
    report = Report()
    hot_path = _target_path(items)
    call_paths = _call_paths(items)
    budget = max(1, int(window * target))
    pin_budget = max(1, int(window * pin_ratio))
    context: list[Item] = []
    current_tokens = 0
    step = 0
    for item in items:
        if item.type == "function_call":
            step += 1
        context.append(item)
        current_tokens += estimate_item_tokens(item)
        if current_tokens <= pressure * window:
            continue
        report.compactions += 1
        cfg = HeatConfig(enabled=heat, tau_steps=tau)
        entries = compute_heat(context, cfg) if heat else {}
        pins = pin_indexes(context, entries, cfg, token_budget=pin_budget) if heat else set()
        if heat:
            kept, tokens = select_keep_set(
                context,
                budget=budget,
                keep_recent_items=8,
                min_kept_items=4,
                pins=pins,
                pin_budget=pin_budget,
            )
            similar, dedup_records = dedup_repeated_reads(context, kept)
        else:
            start, tokens = select_keep_slice(
                context, budget=budget, keep_recent_items=8, min_kept_items=4
            )
            kept = set(range(start, len(context)))
            similar, dedup_records = context, []
        pinned = len([index for index in pins if index < len(context)])
        report.pins += pinned
        report.dedup += len(dedup_records)
        report.kept_tokens.append(tokens)
        current_tokens = tokens

        kept_items = [similar[index] for index in sorted(kept)]
        # 近 20 步内读过的结果，压缩后还剩多少（模型「刚看过」的东西）。
        call_step = {call.call_id: at for at, call in enumerate(context) if call.type == "function_call"}
        recent = [
            index
            for index, entry in enumerate(context)
            if entry.type == "function_call_output"
            and entry.call_id in call_step
            and len(context) - call_step[entry.call_id] <= 60
        ]
        if recent:
            report.recent_checks += len(recent)
            report.recent_kept += len([index for index in recent if index in kept])
        if hot_path:
            before = _latest_result_for(context, hot_path, call_paths)
            report.hot_checks += 1
            if before is not None and before in kept:
                report.hot_kept += 1
        report.detail.append(
            f"#{report.compactions:02d} 省 {len(context) - len(kept_items)} 条 · "
            f"钉住 {pinned} · 去重 {len(dedup_records)} · 保留 {tokens} token"
        )
        context = kept_items
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jsonl", help="messages 记录的 JSONL（每行一条）")
    parser.add_argument("--db", help="api_v1.db（只读打开）")
    parser.add_argument("--turn", required=True, help="turn_id（轮次）")
    parser.add_argument("--window", type=int, default=DEFAULT_WINDOW)
    parser.add_argument("--pressure", type=float, default=DEFAULT_PRESSURE)
    parser.add_argument("--target", type=float, default=DEFAULT_TARGET)
    parser.add_argument("--pin-ratio", type=float, default=0.25)
    parser.add_argument("--tau", type=int, default=8)
    parser.add_argument("--mode", choices=("heat", "tail"), default="heat")
    parser.add_argument("--verbose", action="store_true", help="打印每次压缩的明细")
    args = parser.parse_args(argv)
    if not args.jsonl and not args.db:
        parser.error("需要 --jsonl 或 --db 之一")

    items = load_items(args)
    if not items:
        print("没有读到条目：检查 --turn 是否正确", file=sys.stderr)
        return 2
    report = replay(
        items,
        window=args.window,
        pressure=args.pressure,
        target=args.target,
        pin_ratio=args.pin_ratio,
        heat=args.mode == "heat",
        tau=args.tau,
    )
    print(f"模式 {args.mode} · 条目 {len(items)} · 窗口 {args.window} · "
          f"pressure {args.pressure} · target {args.target}")
    print(f"压缩次数 {report.compactions}")
    print(f"钉住合计 {report.pins} 条 · 去重 {report.dedup} 条")
    print(f"热目标存活 {report.hot_kept}/{report.hot_checks}（{report.hot_rate:.0%}）")
    print(f"近 20 步读到的结果存活 {report.recent_kept}/{report.recent_checks}"
          f"（{report.recent_rate:.0%}）")
    if report.kept_tokens:
        avg = sum(report.kept_tokens) / len(report.kept_tokens)
        print(f"每次保留 {avg:.0f} token（目标 {args.target * args.window:.0f}）")
    if args.verbose:
        for line in report.detail:
            print("  " + line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

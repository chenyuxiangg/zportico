#!/usr/bin/env python3
"""压缩方案评估 CLI：用真实会话语料衡量「压得对不对」。

用法（仓库根）：

    # 单轮体检（默认对比 heat / tail）
    PYTHONPATH=src .venv/bin/python scripts/compaction-eval.py \
        --db /tmp/api_v1.db --turn sess_x:req_y

    # 指定对照组（可重复）：heat / heat-pin40 / no-prune / no-dedup / no-ledger / tail
    ... --turn ... --variant heat --variant tail

    # 整个会话里所有 ≥30 轮的请求做批量汇总
    ... --db /tmp/api_v1.db --session sess_x --min-rounds 30

    # 机器可读 + 门禁（任一指标越线则退出 1）
    ... --turn ... --json --strict

判读见 `docs/compaction-eval.md`：热目标存活、压缩后被迫重读、编辑失败归因
是三条最灵敏的线。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from portico.kernel.compaction_eval import (
    EvalConfig,
    TurnMetrics,
    aggregate,
    evaluate,
    render,
    render_compare,
    variants,
)
from portico.kernel.types import ContentPart, Item

# ---------------------------------------------------------------- 读入


def _item_from_row(row: dict) -> Item | None:
    kind = row.get("item_type") or "message"
    if kind == "reasoning":
        return None
    try:
        content = json.loads(row.get("content_json") or "[]")
    except json.JSONDecodeError:
        content = []
    parts = [
        ContentPart(
            type=raw.get("type") or "text",
            text=raw.get("text"),
            url=raw.get("url"),
            data=raw.get("data"),
            mime_type=raw.get("mime_type"),
        )
        for raw in (content if isinstance(content, list) else [])
        if isinstance(raw, dict)
    ]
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


def load_rows(args: argparse.Namespace) -> dict[str, list[dict]]:
    """返回 turn_id → 按 seq 排序的行。"""
    rows: list[dict] = []
    if args.jsonl:
        with open(args.jsonl, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                rows.append(json.loads(line))
    else:
        conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        if args.turn:
            query = (
                "select seq, turn_id, item_type, role, status, content_json, meta_json"
                " from messages where turn_id = ? order by seq"
            )
            rows = [dict(row) for row in conn.execute(query, (args.turn,))]
        else:
            query = (
                "select seq, turn_id, item_type, role, status, content_json, meta_json"
                " from messages where session_id = ? order by seq"
            )
            rows = [dict(row) for row in conn.execute(query, (args.session,))]
        conn.close()
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        turn = str(row.get("turn_id") or "")
        if not turn:
            continue
        grouped.setdefault(turn, []).append(row)
    for turn in grouped:
        grouped[turn].sort(key=lambda row: row.get("seq") or 0)
    return grouped


def items_for(rows: list[dict]) -> list[Item]:
    return [item for item in (_item_from_row(row) for row in rows) if item is not None]


# ---------------------------------------------------------------- 输出


def _selected_variants(names: list[str], base: argparse.Namespace) -> list[EvalConfig]:
    registry = variants()
    if not names:
        names = ["heat", "tail"]
    out: list[EvalConfig] = []
    for name in names:
        if name not in registry:
            raise SystemExit(f"未知对照组 {name}（可选：{', '.join(sorted(registry))}）")
        config = registry[name]
        if base.window:
            config.window = base.window
        if base.pressure:
            config.pressure = base.pressure
        if base.target:
            config.target = base.target
        out.append(config)
    return out


def _strict_failures(metrics: TurnMetrics) -> list[str]:
    """门禁判据：只收「客观越线」，不收主观建议。"""
    failures: list[str] = []
    if metrics.compactions > 8:
        failures.append(f"压缩 {metrics.compactions} 次 > 8")
    if metrics.hot_checks and metrics.hot_rate < 0.9:
        failures.append(f"热目标存活 {metrics.hot_rate:.0%} < 90%")
    if metrics.objective_checks and metrics.objective_rate < 1.0:
        failures.append("用户目标在压缩后丢失")
    if metrics.edit_failures_without_source:
        failures.append(f"{metrics.edit_failures_without_source} 次编辑失败源于原文被压走")
    if metrics.rereads_after_compaction > 5:
        failures.append(f"压缩后被迫重读 {metrics.rereads_after_compaction} 次 > 5")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jsonl", help="messages 记录的 JSONL（每行一条）")
    parser.add_argument("--db", help="api_v1.db（只读打开）")
    parser.add_argument("--turn", help="单个 turn_id")
    parser.add_argument("--session", help="会话 id（配合 --min-rounds 做批量）")
    parser.add_argument(
        "--min-rounds", type=int, default=0, help="批量时只看工具调用 ≥N 次的请求"
    )
    parser.add_argument("--variant", action="append", default=[], help="对照组，可重复")
    parser.add_argument("--window", type=int, default=0, help="覆盖上下文窗口")
    parser.add_argument("--pressure", type=float, default=0.0, help="覆盖压力线")
    parser.add_argument("--target", type=float, default=0.0, help="覆盖压缩目标")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--strict", action="store_true", help="指标越线时退出 1")
    parser.add_argument("--verbose", "-v", action="store_true", help="打印压缩时间线")
    args = parser.parse_args(argv)
    if not args.jsonl and not args.db:
        parser.error("需要 --jsonl 或 --db 之一")
    if not args.turn and not args.session:
        parser.error("需要 --turn 或 --session 之一")

    grouped = load_rows(args)
    turns: dict[str, list[Item]] = {}
    for turn, rows in grouped.items():
        if args.turn and turn != args.turn:
            continue
        items = items_for(rows)
        if not items:
            continue
        if args.min_rounds:
            calls = sum(1 for item in items if item.type == "function_call")
            if calls < args.min_rounds:
                continue
        turns[turn] = items
    if not turns:
        print("没有读到符合条件的条目：检查 --turn / --session / --min-rounds", file=sys.stderr)
        return 2

    selected = _selected_variants(args.variant, args)
    reports = {
        turn: {config.label(): evaluate(items, config) for config in selected}
        for turn, items in turns.items()
    }
    failures = sorted(
        {
            failure
            for per_turn in reports.values()
            for metrics in per_turn.values()
            for failure in _strict_failures(metrics)
        }
    )

    if args.json:
        payload = {
            "turns": {
                turn: {name: metrics.to_dict() for name, metrics in per_turn.items()}
                for turn, per_turn in reports.items()
            },
            "aggregate": {
                config.label(): aggregate(
                    [per_turn[config.label()] for per_turn in reports.values()]
                )
                for config in selected
            },
            "strict_failures": failures,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for turn, per_turn in reports.items():
            print(f"== {turn} ==")
            if len(selected) == 1:
                config = selected[0]
                print(render(per_turn[config.label()], config))
            else:
                print(render_compare([(config, per_turn[config.label()]) for config in selected]))
            print()
        if len(reports) > 1:
            print("== 汇总（各轮中位数） ==")
            for config in selected:
                summary = aggregate([per_turn[config.label()] for per_turn in reports.values()])
                print(
                    f"{config.label():<14} 请求 {summary['turns']}"
                    f" · 压缩合计 {summary['compactions_total']}"
                    f" · 每 {summary['rounds_per_compaction']} 轮一次"
                    f" · 热存活 {summary['hot_rate']:.0%}"
                    f" · 目标 {summary['objective_rate']:.0%}"
                    f" · 近60步 {summary['recent_rate']:.0%}"
                    f" · 重复读 {summary['duplicate_rate']:.0%}"
                    f" · 被迫重读 {summary['rereads_after_compaction']}"
                    f" · 原文缺失致编辑失败 {summary['edit_failures_without_source']}"
                )
        if args.verbose:
            for turn, per_turn in reports.items():
                for config in selected:
                    metrics = per_turn[config.label()]
                    print(f"-- {turn} / {config.label()} 压缩时间线 --")
                    for event in metrics.timeline:
                        flags = []
                        if not event.hot_kept:
                            flags.append("热丢失")
                        if event.edit_dense:
                            flags.append("编辑密集")
                        suffix = f"  [{'/'.join(flags)}]" if flags else ""
                        print(
                            f"  #{event.round:>3} 丢 {event.dropped:>3} 留 {event.kept:>3}"
                            f" 钉 {event.pins:>2} 去重 {event.dedup:>2}"
                            f" {event.tokens_after:,} token{suffix}"
                        )

    if args.strict and failures:
        if not args.json:
            print("\n门禁失败：", file=sys.stderr)
            for failure in failures:
                print(f"- {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

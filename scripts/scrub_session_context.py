#!/usr/bin/env python3
"""一次性清洗：把历史消息里的「工具调用标记」与「明文凭据」换成占位。

两类脏东西都来自同一个缺口——工具输出被原样回灌进模型历史：

1. 工具调用文本标记（DSML）。线上 sess_2029c86c820842b0：22:38 只吐了闭标签，
   旧判据漏判成 completed，残片留在上下文里；22:49 模型照着写整段标记，整轮
   作废。代码侧已改成「能解析就复原、解析不了清洗 + 重试」，这里清存量。
2. 明文凭据。线上 5 个会话的历史里各留了一份 `PORTICO_GIT_TOKEN=github_pat_…`
   与 `PORTICO_AUTH_PASSWORD=…`（`cat deploy/.env`、`docker inspect` 这类命令
   打出来的），随每一轮请求发给了厂商。代码侧已在工具结果出口脱敏，这里清存量。

用法（部署机上，先 dry-run）：

    python3 scripts/scrub_session_context.py --db /opt/zportico/data/api_v1.db
    python3 scripts/scrub_session_context.py --db /opt/zportico/data/api_v1.db --apply

`--apply` 会先用 sqlite 在线备份写一份 `<db>.bak-<时间戳>`，再在单个事务里改写
命中的行；`meta_json` 打上 `markup_redacted` / `secrets_redacted`（这两个键不会
被重建成请求条目，模型看不到）。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from portico.kernel.redaction import redact_secrets  # noqa: E402
from portico.kernel.tool_markup import (  # noqa: E402
    redact_tool_markup,
    strip_markup_placeholder,
)

#: 只捞可能命中的行；具体判定交给两个纯函数（避免 LIKE 漏掉变体）。
_CANDIDATES = (
    "content_json LIKE '%DSML%' OR content_json LIKE '%tool▁calls%'"
    # 厂商把 DSML 块转成结构化调用后留下的裸闭合标签（不带 DSML 字样）：
    # sess_af504f650fd04a21 一轮 14 条残片里 12 条是这种，旧脚本一条都捞不到。
    " OR content_json LIKE '%</parameter>%' OR content_json LIKE '%</invoke>%'"
    " OR content_json LIKE '%</tool_calls>%' OR content_json LIKE '%已丢弃%'"
    " OR content_json LIKE '%TOKEN%' OR content_json LIKE '%PASSWORD%'"
    " OR content_json LIKE '%SECRET%' OR content_json LIKE '%Bearer%'"
)


def _scrub(content_json: str) -> tuple[str, dict[str, int]]:
    """洗一条消息的 content；返回（新的 content_json，各类改动计数）。"""
    stats = {"markup": 0, "secrets": 0}
    try:
        parts = json.loads(content_json or "[]")
    except (TypeError, ValueError):
        return content_json, stats
    if not isinstance(parts, list):
        return content_json, stats
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "text":
            continue
        text = part.get("text") or ""
        if not text:
            continue
        # redact_tool_markup 自带两种形态：带 DSML 字样的标记（换占位），以及
        # 厂商解析后留下的裸闭合标签残片（只剥尾巴）；旧版「裸标签 + 占位」也能补干净。
        # 静默清洗：标记与旧的「已丢弃」占位都删掉。占位那句话模型会当成新标记
        # 照抄（线上 2026-12-30 20:54 之后每段正文后面都跟一条），不能再往历史里写。
        cleaned = strip_markup_placeholder(redact_tool_markup(text, note=None))
        if cleaned != text:
            part["text"] = cleaned
            stats["markup"] += 1
            text = cleaned
        cleaned, hits = redact_secrets(text)
        if hits:
            part["text"] = cleaned
            stats["secrets"] += hits
    return json.dumps(parts, ensure_ascii=False), stats


def _scan(conn: sqlite3.Connection) -> list[tuple[str, str, str, dict[str, int]]]:
    rows = conn.execute(
        "SELECT id, session_id, content_json, meta_json FROM messages WHERE " + _CANDIDATES
    ).fetchall()
    hits: list[tuple[str, str, str, dict[str, int]]] = []
    for message_id, session_id, content_json, _meta_json in rows:
        cleaned, stats = _scrub(content_json)
        if stats["markup"] or stats["secrets"]:
            hits.append((message_id, session_id, cleaned, stats))
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="清洗历史消息里的调用标记与明文凭据")
    parser.add_argument("--db", required=True, type=Path, help="api_v1.db 路径")
    parser.add_argument("--apply", action="store_true", help="真正改写（默认只报告）")
    parser.add_argument("--limit", type=int, default=3, help="dry-run 打印几条样例（默认 3）")
    parser.add_argument(
        "--kind",
        choices=("all", "markup", "secrets"),
        default="all",
        help="只清某一类（默认两类都清）",
    )
    args = parser.parse_args(argv)

    if not args.db.is_file():
        print(f"找不到数据库：{args.db}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(args.db)
    try:
        hits = []
        for message_id, session_id, cleaned, stats in _scan(conn):
            if args.kind == "markup":
                stats = {**stats, "secrets": 0}
            elif args.kind == "secrets":
                stats = {**stats, "markup": 0}
            if stats["markup"] or stats["secrets"]:
                hits.append((message_id, session_id, cleaned, stats))

        markup_total = sum(item[3]["markup"] for item in hits)
        secret_total = sum(item[3]["secrets"] for item in hits)
        print(
            f"命中消息：{len(hits)} 条（标记 {markup_total} 段 / 凭据 {secret_total} 处），"
            f"涉及会话：{len({item[1] for item in hits})} 个"
        )
        for message_id, session_id, _cleaned, stats in hits[: max(0, args.limit)]:
            print(f"  - {message_id} @ {session_id}：{stats}")
        if not args.apply:
            print("（dry-run）确认无误后加 --apply 改写；会先备份。")
            return 0
        if not hits:
            return 0

        backup = args.db.with_name(
            args.db.name + ".bak-" + datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        )
        dest = sqlite3.connect(backup)
        try:
            conn.backup(dest)
        finally:
            dest.close()
        print(f"已备份：{backup}")

        with conn:
            for message_id, _session_id, cleaned, stats in hits:
                row = conn.execute(
                    "SELECT meta_json FROM messages WHERE id = ?", (message_id,)
                ).fetchone()
                meta: dict = {}
                if row and row[0]:
                    try:
                        loaded = json.loads(row[0])
                        meta = loaded if isinstance(loaded, dict) else {}
                    except (TypeError, ValueError):
                        meta = {}
                if stats["markup"]:
                    meta["markup_redacted"] = True
                if stats["secrets"]:
                    meta["secrets_redacted"] = True
                conn.execute(
                    "UPDATE messages SET content_json = ?, meta_json = ? WHERE id = ?",
                    (cleaned, json.dumps(meta, ensure_ascii=False), message_id),
                )
        print(f"已改写：{len(hits)} 条")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

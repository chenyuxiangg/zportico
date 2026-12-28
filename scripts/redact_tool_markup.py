#!/usr/bin/env python3
"""一次性清洗：把历史消息里的「工具调用文本标记」换成占位。

为什么需要：线上 sess_2029c86c820842b0（2026-12-28）里，模型在 22:38 只吐了
闭标签（`</｜｜DSML｜｜ parameter>`），旧判据只认开标签，于是这一轮被当成正常
回答收下，残片留在了上下文里；22:49 模型照着写整段标记，整轮被
`ToolCallMarkup` 判死。代码侧已改成「能解析就复原、解析不了清洗 + 重试」，
这个脚本处理**存量**会话：把已经落库的标记换成占位，避免旧范例继续被模仿。

用法（部署机上，先 dry-run）：

    python3 scripts/redact_tool_markup.py --db /opt/zportico/data/api_v1.db
    python3 scripts/redact_tool_markup.py --db /opt/zportico/data/api_v1.db --apply

`--apply` 会先用 sqlite 的在线备份写一份 `<db>.bak-<时间戳>`，再在单个事务里
改写命中的行，并在 `meta_json` 打上 `markup_redacted: true`（该键不会被重建
成请求条目，见 `api_v1_store._item_dict`；模型看不到它）。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from portico.kernel.tool_markup import find_tool_markup, redact_tool_markup  # noqa: E402

#: 只捞可能命中的行；具体判定交给 `find_tool_markup`（避免 LIKE 漏掉半角变体）。
_CANDIDATES = "content_json LIKE '%DSML%' OR content_json LIKE '%tool▁calls%'"


def _redact_content(content_json: str) -> tuple[str, int]:
    """把一条消息的 content 洗一遍；返回（新的 content_json，改动的分段数）。"""
    try:
        parts = json.loads(content_json or "[]")
    except (TypeError, ValueError):
        return content_json, 0
    if not isinstance(parts, list):
        return content_json, 0
    changed = 0
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "text":
            continue
        text = part.get("text") or ""
        if not text or find_tool_markup(text) is None:
            continue
        cleaned = redact_tool_markup(text)
        if cleaned != text:
            part["text"] = cleaned
            changed += 1
    return json.dumps(parts, ensure_ascii=False), changed


def _scan(conn: sqlite3.Connection) -> list[tuple[str, str, str, int]]:
    rows = conn.execute(
        "SELECT id, session_id, content_json, meta_json FROM messages WHERE " + _CANDIDATES
    ).fetchall()
    hits: list[tuple[str, str, str, int]] = []
    for row in rows:
        message_id, session_id, content_json, meta_json = row
        cleaned, changed = _redact_content(content_json)
        if changed:
            hits.append((message_id, session_id, cleaned, changed))
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把历史消息里的工具调用文本标记换成占位")
    parser.add_argument("--db", required=True, type=Path, help="api_v1.db 路径")
    parser.add_argument("--apply", action="store_true", help="真正改写（默认只报告）")
    parser.add_argument("--limit", type=int, default=3, help="dry-run 打印几条样例（默认 3）")
    args = parser.parse_args(argv)

    if not args.db.is_file():
        print(f"找不到数据库：{args.db}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(args.db)
    try:
        hits = _scan(conn)
        print(f"命中消息：{len(hits)} 条，涉及会话：{len({h[1] for h in hits})} 个")
        for message_id, session_id, cleaned, changed in hits[: max(0, args.limit)]:
            print(f"  - {message_id} @ {session_id}（{changed} 段）")
            print(f"    改写后 120 字：{cleaned[:120]}")
        if not args.apply:
            print("（dry-run）确认无误后加 --apply 改写；会先备份。")
            return 0
        if not hits:
            return 0

        backup = args.db.with_name(args.db.name + ".bak-" + datetime.now(UTC).strftime("%Y%m%d%H%M%S"))
        dest = sqlite3.connect(backup)
        try:
            conn.backup(dest)
        finally:
            dest.close()
        print(f"已备份：{backup}")

        with conn:
            for message_id, _session_id, cleaned, _changed in hits:
                row = conn.execute(
                    "SELECT meta_json FROM messages WHERE id = ?", (message_id,)
                ).fetchone()
                meta = {}
                if row and row[0]:
                    try:
                        loaded = json.loads(row[0])
                        meta = loaded if isinstance(loaded, dict) else {}
                    except (TypeError, ValueError):
                        meta = {}
                meta["markup_redacted"] = True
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

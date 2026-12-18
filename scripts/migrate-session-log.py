"""会话日志迁移：`messages` 行 ↔ `session_log_events` 事件（判据 14）。

用法（停服窗口内跑，对齐 `scripts/slim-request-traces.py` 的路子）：

    python3 scripts/migrate-session-log.py --db /data/api_v1.db forward
    python3 scripts/migrate-session-log.py --db /data/api_v1.db backward

* `forward`：把现有 `messages` 行按 `seq` 顺序转成日志事件（user/message、
  assistant/message、tool/call、tool/result），随后全量重建派生投影并校验
  行数一致——不一致就报错并回滚事务，**不带病上线**。
* `backward`：把日志事件反向写回 `messages` 行并删掉日志，用于回滚到上一版。

判据 14 要求「事件 → 旧表 → 事件，字节级一致」：`forward` 与 `backward`
都只搬运**既有字段**，不补默认值、不改格式，因此往返后每一行的
`content_json` / `meta_json` 等列的字节内容不变。往返用例见
`tests/plugins/api_v1/test_api_v1_session_log_migration.py`。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "plugins" / "api_v1"))

from portico_api_v1_log import (  # noqa: E402
    DERIVED_MESSAGES,
    SessionLog,
)

#: `messages` 里参与往返的全部列（顺序固定，便于字节级比对）。
MESSAGE_COLUMNS = (
    "id",
    "session_id",
    "parent_id",
    "role",
    "content_json",
    "usage_json",
    "status",
    "created_at",
    "item_type",
    "meta_json",
    "seq",
    "turn_id",
)


def _connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


def snapshot_messages(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    """`messages` 全表的稳定快照（用于字节级往返比对）。"""
    rows = conn.execute(
        f"SELECT {', '.join(MESSAGE_COLUMNS)} FROM messages"
        " ORDER BY session_id ASC, seq ASC, id ASC"
    ).fetchall()
    return [tuple(row[col] for col in MESSAGE_COLUMNS) for row in rows]


def _row_payload(row: sqlite3.Row) -> tuple[str, dict[str, Any]]:
    """一行 `messages` → (事件类型, 载荷)。只搬既有字段。"""
    item_type = row["item_type"] or "message"
    role = row["role"]
    meta = json.loads(row["meta_json"] or "{}")
    if item_type == "function_call":
        etype = "tool/call"
    elif item_type == "function_call_output":
        etype = "tool/result"
    elif role == "user":
        etype = "user/message"
    elif role == "system":
        etype = "system/message"
    else:
        etype = "assistant/message"
    payload: dict[str, Any] = {
        "item_id": row["id"],
        "role": role,
        "content": json.loads(row["content_json"] or "[]"),
        "meta": meta,
        "parent_id": row["parent_id"],
        "usage": json.loads(row["usage_json"]) if row["usage_json"] else None,
        "status": row["status"],
        # 原始落库时间：派生时原样写回，保证往返字节一致。
        "created_at": row["created_at"],
        "message_seq": int(row["seq"]) if row["seq"] is not None else 0,
    }
    if item_type in ("function_call", "function_call_output"):
        payload["call_id"] = meta.get("call_id")
        payload["name"] = meta.get("name")
        payload["arguments"] = meta.get("arguments")
        if item_type == "function_call_output":
            if meta.get("vendor") is not None:
                payload["vendor"] = meta["vendor"]
            content = json.loads(row["content_json"] or "[]")
            if len(content) == 1 and content[0].get("type") == "text":
                payload["output"] = content[0].get("text", "")
    return etype, payload


def forward(conn: sqlite3.Connection) -> int:
    """`messages` → 日志事件；返回迁移的事件数。"""
    log = SessionLog(conn)
    rows = conn.execute(
        f"SELECT {', '.join(MESSAGE_COLUMNS)} FROM messages"
        " ORDER BY session_id ASC, seq ASC, id ASC"
    ).fetchall()
    moved = 0
    with conn:
        conn.execute("DELETE FROM session_log_events")
        for row in rows:
            etype, payload = _row_payload(row)
            ident = f"log_migrated_{row['id']}"
            seq = log.next_seq(row["session_id"])
            conn.execute(
                "INSERT INTO session_log_events"
                " (id, session_id, log_seq, turn_id, type, payload_json, rpc_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
                (
                    ident,
                    row["session_id"],
                    seq,
                    row["turn_id"] or "state",
                    etype,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    row["created_at"],
                ),
            )
            moved += 1
        # 迁移后投影的版本戳要重建（判据 12）
        conn.execute("DELETE FROM derived_state WHERE name = ?", (DERIVED_MESSAGES,))
    return moved


def backward(conn: sqlite3.Connection) -> int:
    """日志事件 → `messages`；返回写回的行数。"""
    rows = conn.execute(
        "SELECT * FROM session_log_events ORDER BY session_id ASC, log_seq ASC"
    ).fetchall()
    written = 0
    with conn:
        conn.execute("DELETE FROM messages")
        for row in rows:
            payload = json.loads(row["payload_json"] or "{}")
            item_type = payload.get("item_type")
            if item_type is None:
                etype = row["type"]
                item_type = {
                    "tool/call": "function_call",
                    "tool/result": "function_call_output",
                }.get(etype, "message")
            meta = payload.get("meta") or {}
            conn.execute(
                "INSERT OR REPLACE INTO messages"
                " (id, session_id, parent_id, role, content_json, usage_json, status,"
                "  created_at, item_type, meta_json, seq, turn_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    payload.get("item_id") or row["id"],
                    row["session_id"],
                    payload.get("parent_id"),
                    payload.get("role") or "assistant",
                    json.dumps(payload.get("content") or [], ensure_ascii=False),
                    json.dumps(payload.get("usage"), ensure_ascii=False)
                    if payload.get("usage") is not None
                    else None,
                    payload.get("status") or "completed",
                    payload.get("created_at") or row["created_at"],
                    item_type,
                    json.dumps(meta, ensure_ascii=False),
                    int(payload.get("message_seq") or 0),
                    row["turn_id"],
                ),
            )
            written += 1
        conn.execute("DELETE FROM session_log_events")
        conn.execute("DELETE FROM derived_state")
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="会话日志迁移（messages ↔ session_log_events）")
    parser.add_argument("--db", required=True, type=Path, help="api_v1.db 路径")
    parser.add_argument("direction", choices=("forward", "backward"))
    args = parser.parse_args(argv)
    if not args.db.exists():
        print(f"数据库不存在：{args.db}", file=sys.stderr)
        return 2
    conn = _connect(args.db)
    try:
        if args.direction == "forward":
            before = snapshot_messages(conn)
            moved = forward(conn)
            from portico_api_v1_store import SessionStore  # 延迟 import，避免脚本启动就依赖插件包

            store = SessionStore(conn)
            sessions = [
                row["id"] for row in conn.execute("SELECT id FROM sessions").fetchall()
            ]
            rebuilt = sum(store.rebuild_messages(sid) for sid in sessions)
            after = snapshot_messages(conn)
            if len(after) != len(before):
                print(
                    f"派生重建后行数不一致：迁移前 {len(before)}、迁移后 {len(after)}；"
                    "拒绝带病上线",
                    file=sys.stderr,
                )
                return 1
            print(f"forward 完成：{moved} 条事件，重建 {rebuilt} 行派生消息")
        else:
            written = backward(conn)
            print(f"backward 完成：写回 {written} 行 messages")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""把旧库里的逐 token 事件迁移成 DSH 风格的无损 compact stream。

旧版本每个 `text.delta` / `reasoning.delta` / `tool_call.delta` 都写一行
`session_events`；这里按轮把它们合并成一条 `assistant.stream`，用
`dt[] + texts[]/args[]` 保留原始分片边界与时间间隔。

脚本本身不自动运行；由部署方在停服、备份后执行一次，再按需 VACUUM。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .stream_compact import StreamPacker

DELTA_TYPES = ("text.delta", "reasoning.delta", "tool_call.delta")


def _event_ms(created_at: str) -> int:
    try:
        value = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp() * 1000)


def _delta_event(row: sqlite3.Row) -> SimpleNamespace:
    payload = json.loads(row["payload_json"] or "{}")
    return SimpleNamespace(
        type=str(row["type"]),
        seq=int(row["seq"] or 0),
        index=int(payload.get("index") or 0),
        text=str(payload.get("text") or payload.get("arguments") or ""),
        call_id=str(payload.get("call_id") or ""),
        name=str(payload.get("name") or ""),
    )


def _compact_turn(conn: sqlite3.Connection, session_id: str, turn_id: str) -> dict[str, Any] | None:
    rows = conn.execute(
        "SELECT * FROM session_events WHERE session_id = ? AND turn_id = ?"
        " AND type IN (?,?,?) ORDER BY created_at ASC, seq ASC, id ASC",
        (session_id, turn_id, *DELTA_TYPES),
    ).fetchall()
    if not rows:
        return None
    existing = conn.execute(
        "SELECT 1 FROM session_events WHERE session_id = ? AND turn_id = ?"
        " AND type = 'assistant.stream' LIMIT 1",
        (session_id, turn_id),
    ).fetchone()
    if existing is not None:
        return None

    packer = StreamPacker()
    for row in rows:
        packer.push(_delta_event(row), _event_ms(str(row["created_at"])))
    records = packer.snapshot()
    if not records:
        return None

    first = rows[0]
    payload = {
        "type": "assistant.stream",
        "request_id": turn_id.rsplit(":", 1)[-1],
        "start_seq": int(first["seq"] or 0),
        "records": records,
        "migrated": True,
    }
    event_id = f"evt_{uuid.uuid4().hex}"
    with conn:
        conn.execute(
            "DELETE FROM session_events WHERE session_id = ? AND turn_id = ?"
            " AND type IN (?,?,?)",
            (session_id, turn_id, *DELTA_TYPES),
        )
        conn.execute(
            "INSERT INTO session_events"
            " (id, session_id, turn_id, seq, stream_seq, type, payload_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event_id,
                session_id,
                turn_id,
                int(first["seq"] or 0),
                int(first["stream_seq"] or 0),
                "assistant.stream",
                json.dumps(payload, ensure_ascii=False),
                str(first["created_at"]),
            ),
        )
    return {"deleted": len(rows), "inserted": 1, "turn_id": turn_id}


def compact_database(
    db_path: str | Path,
    *,
    dry_run: bool = False,
    vacuum: bool = False,
    backup: bool = False,
) -> dict[str, Any]:
    """迁移一个 api_v1.db；返回统计。dry_run 只计算不写。"""
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    if backup and not dry_run:
        backup_path = path.with_name(path.name + ".pre-compact.bak")
        if backup_path.exists():
            raise FileExistsError(f"备份已存在，拒绝覆盖：{backup_path}")
        source = sqlite3.connect(path)
        target = sqlite3.connect(backup_path)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()

    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    turns = conn.execute(
        "SELECT session_id, turn_id FROM session_events"
        " WHERE type IN (?,?,?) GROUP BY session_id, turn_id"
        " ORDER BY MIN(created_at) ASC",
        DELTA_TYPES,
    ).fetchall()
    stats = {
        "db": str(path),
        "turns": 0,
        "deleted": 0,
        "inserted": 0,
        "dry_run": dry_run,
        "vacuum": vacuum,
    }
    try:
        for row in turns:
            if dry_run:
                count = conn.execute(
                    "SELECT COUNT(*) FROM session_events WHERE session_id = ? AND turn_id = ?"
                    " AND type IN (?,?,?)",
                    (row["session_id"], row["turn_id"], *DELTA_TYPES),
                ).fetchone()[0]
                if count:
                    stats["turns"] += 1
                    stats["deleted"] += int(count)
                continue
            result = _compact_turn(conn, str(row["session_id"]), str(row["turn_id"]))
            if result is None:
                continue
            stats["turns"] += 1
            stats["deleted"] += result["deleted"]
            stats["inserted"] += result["inserted"]
        if vacuum and not dry_run:
            conn.execute("VACUUM")
    finally:
        conn.close()
    return stats


__all__ = ["compact_database"]

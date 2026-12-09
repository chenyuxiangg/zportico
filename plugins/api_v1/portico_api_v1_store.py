"""api.v1 的会话与消息存储。

M0 只做线性追加：每条消息的 `parent_id` 指向该会话上一条消息；
消息树（重新生成 / 分支）在 M1 落地。
"""
from __future__ import annotations

import base64
import binascii
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any

from portico.kernel.errors import InvalidRequest

ROLES = ("system", "user", "assistant", "tool")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def encode_cursor(created_at: str, ident: str) -> str:
    """把 (created_at, id) 编码成不透明的游标。"""
    raw = json.dumps({"t": created_at, "i": ident}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, str]:
    padding = "=" * (-len(cursor) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + padding).decode("utf-8"))
        return str(data["t"]), str(data["i"])
    except (ValueError, KeyError, TypeError, binascii.Error, UnicodeDecodeError) as exc:
        raise InvalidRequest(f"游标非法：{cursor}") from exc


def _session_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"] or "",
        "model": row["model"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "message_count": int(row["message_count"]),
    }


def _message_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "parent_id": row["parent_id"],
        "role": row["role"],
        "content": json.loads(row["content_json"] or "[]"),
        "usage": json.loads(row["usage_json"]) if row["usage_json"] else None,
        "status": row["status"],
        "created_at": row["created_at"],
    }


def _event_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "turn_id": row["turn_id"],
        "seq": int(row["seq"]),
        "type": row["type"],
        "payload": json.loads(row["payload_json"] or "{}"),
        "created_at": row["created_at"],
    }


def _brief_value(value: Any, depth: int = 0) -> Any:
    """瘦身载荷：长文本只留开头，嵌套太深的只留规模。

    列表接口要的是「有哪些事件」，不是事件里的全部内容；
    完整载荷留给按轮回放的接口。深度上限要够深，否则请求摘要里的
    消息条目会被整个折叠掉，看不出这一轮带了什么。
    """
    if isinstance(value, str):
        return value if len(value) <= 160 else value[:160] + "…"
    if isinstance(value, list):
        if depth >= 8:
            return f"[{len(value)} 项]"
        return [_brief_value(item, depth + 1) for item in value[:20]]
    if isinstance(value, dict):
        if depth >= 8:
            return f"{{…{len(value)} 项}}"
        return {key: _brief_value(item, depth + 1) for key, item in value.items()}
    return value


class SessionStore:
    """会话与消息的读写。所有方法都是同步的，调用点不得在事务中 await。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # ---------- 会话 ----------

    def create_session(
        self, *, title: str | None = None, model: str | None = None
    ) -> dict[str, Any]:
        session_id = new_id("sess")
        now = utcnow_iso()
        with self._conn:
            self._conn.execute(
                "INSERT INTO sessions (id, title, model, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (session_id, title or "", model, now, now),
            )
        return self.get_session(session_id)  # type: ignore[return-value]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT s.id, s.title, s.model, s.created_at, s.updated_at,"
            " (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS message_count"
            " FROM sessions s WHERE s.id = ?",
            (session_id,),
        ).fetchone()
        return _session_dict(row) if row is not None else None

    def list_sessions(
        self, *, cursor: str | None = None, limit: int = 20
    ) -> tuple[list[dict[str, Any]], str | None]:
        """按创建时间倒序返回会话（最新在前），游标分页。"""
        sql = (
            "SELECT s.id, s.title, s.model, s.created_at, s.updated_at,"
            " (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS message_count"
            " FROM sessions s"
        )
        params: list[Any] = []
        if cursor:
            created_at, ident = decode_cursor(cursor)
            sql += " WHERE (s.created_at < ? OR (s.created_at = ? AND s.id < ?))"
            params += [created_at, created_at, ident]
        sql += " ORDER BY s.created_at DESC, s.id DESC LIMIT ?"
        params.append(limit + 1)
        rows = self._conn.execute(sql, params).fetchall()
        items = [_session_dict(row) for row in rows[:limit]]
        next_cursor = None
        if len(rows) > limit and items:
            last = items[-1]
            next_cursor = encode_cursor(last["created_at"], last["id"])
        return items, next_cursor

    def update_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        model: str | None = None,
        set_model: bool = False,
    ) -> dict[str, Any] | None:
        if self.get_session(session_id) is None:
            return None
        fields: list[str] = []
        params: list[Any] = []
        if title is not None:
            fields.append("title = ?")
            params.append(title)
        if set_model:
            fields.append("model = ?")
            params.append(model)
        if fields:
            fields.append("updated_at = ?")
            params.append(utcnow_iso())
            params.append(session_id)
            with self._conn:
                self._conn.execute(
                    f"UPDATE sessions SET {', '.join(fields)} WHERE id = ?", params
                )
        return self.get_session(session_id)

    def delete_session(self, session_id: str) -> bool:
        with self._conn:
            cursor = self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            self._conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM session_events WHERE session_id = ?", (session_id,))
        return cursor.rowcount > 0

    def touch_session(self, session_id: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (utcnow_iso(), session_id),
            )

    # ---------- 消息 ----------

    def add_message(
        self,
        *,
        session_id: str,
        role: str,
        content: list[dict[str, Any]],
        parent_id: str | None = None,
        usage: dict[str, Any] | None = None,
        status: str = "completed",
        message_id: str | None = None,
    ) -> dict[str, Any]:
        ident = message_id or new_id("msg")
        now = utcnow_iso()
        with self._conn:
            self._conn.execute(
                "INSERT INTO messages"
                " (id, session_id, parent_id, role, content_json, usage_json, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    ident,
                    session_id,
                    parent_id,
                    role,
                    json.dumps(content, ensure_ascii=False),
                    json.dumps(usage, ensure_ascii=False) if usage is not None else None,
                    status,
                    now,
                ),
            )
        return {
            "id": ident,
            "session_id": session_id,
            "parent_id": parent_id,
            "role": role,
            "content": content,
            "usage": usage,
            "status": status,
            "created_at": now,
        }

    def list_messages(
        self, *, session_id: str, cursor: str | None = None, limit: int = 100
    ) -> tuple[list[dict[str, Any]], str | None]:
        """按创建时间升序返回消息，游标分页。"""
        sql = "SELECT * FROM messages WHERE session_id = ?"
        params: list[Any] = [session_id]
        if cursor:
            created_at, ident = decode_cursor(cursor)
            sql += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            params += [created_at, created_at, ident]
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(limit + 1)
        rows = self._conn.execute(sql, params).fetchall()
        items = [_message_dict(row) for row in rows[:limit]]
        next_cursor = None
        if len(rows) > limit and items:
            last = items[-1]
            next_cursor = encode_cursor(last["created_at"], last["id"])
        return items, next_cursor

    def last_message_id(self, session_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT id FROM messages WHERE session_id = ?"
            " ORDER BY created_at DESC, id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return row["id"] if row is not None else None

    def history_items(self, session_id: str) -> list[dict[str, Any]]:
        """会话历史消息，按时间升序；用于拼装下一次请求的 items。"""
        rows = self._conn.execute(
            "SELECT role, content_json FROM messages WHERE session_id = ?"
            " ORDER BY created_at ASC, id ASC",
            (session_id,),
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            if row["role"] not in ROLES:
                continue
            items.append(
                {
                    "type": "message",
                    "role": row["role"],
                    "content": json.loads(row["content_json"] or "[]"),
                }
            )
        return items

    # ---------- 事件流 ----------

    def append_event(
        self,
        *,
        session_id: str,
        turn_id: str,
        seq: int,
        type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """追加一条事件。事件流只追加，不改写。"""
        ident = new_id("evt")
        now = utcnow_iso()
        with self._conn:
            self._conn.execute(
                "INSERT INTO session_events"
                " (id, session_id, turn_id, seq, type, payload_json, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    ident,
                    session_id,
                    turn_id,
                    seq,
                    type,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    now,
                ),
            )
        return {
            "id": ident,
            "session_id": session_id,
            "turn_id": turn_id,
            "seq": seq,
            "type": type,
            "payload": payload,
            "created_at": now,
        }

    def list_events(
        self, *, session_id: str, cursor: str | None = None, limit: int = 200
    ) -> tuple[list[dict[str, Any]], str | None]:
        """按时间升序返回事件流，游标分页；载荷是瘦身过的摘要。"""
        sql = "SELECT * FROM session_events WHERE session_id = ?"
        params: list[Any] = [session_id]
        if cursor:
            created_at, ident = decode_cursor(cursor)
            sql += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            params += [created_at, created_at, ident]
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(limit + 1)
        rows = self._conn.execute(sql, params).fetchall()
        items = []
        for row in rows[:limit]:
            item = _event_dict(row)
            item["payload"] = _brief_value(item["payload"])
            items.append(item)
        next_cursor = None
        if len(rows) > limit and items:
            last = items[-1]
            next_cursor = encode_cursor(last["created_at"], last["id"])
        return items, next_cursor

    def turn_events(self, *, session_id: str, turn_id: str) -> list[dict[str, Any]]:
        """一轮生成的全部事件，按 seq 升序；用于回放。"""
        rows = self._conn.execute(
            "SELECT * FROM session_events WHERE session_id = ? AND turn_id = ?"
            " ORDER BY seq ASC",
            (session_id, turn_id),
        ).fetchall()
        return [_event_dict(row) for row in rows]

    def turn_ids(self, session_id: str) -> list[str]:
        """会话里出现过的生成轮次，按时间升序。"""
        rows = self._conn.execute(
            "SELECT DISTINCT turn_id FROM session_events WHERE session_id = ?"
            " ORDER BY MIN(created_at) ASC, turn_id ASC",
            (session_id,),
        ).fetchall()
        return [row["turn_id"] for row in rows]

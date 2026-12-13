"""api.v1 的会话与消息存储。

M0 只做线性追加：每条消息的 `parent_id` 指向该会话上一条消息；
消息树（重新生成 / 分支）在 M1 落地。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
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
    keys = row.keys()
    return {
        "id": row["id"],
        "title": row["title"] or "",
        "model": row["model"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "message_count": int(row["message_count"]),
        # ADE：工作区与 worktree 字段（迁移 003 之后才有，旧库列缺省）
        "workspace": row["workspace"] if "workspace" in keys else None,
        "repo": row["repo"] if "repo" in keys else None,
        "branch": row["branch"] if "branch" in keys else None,
        "base_ref": row["base_ref"] if "base_ref" in keys else None,
        "worktree_status": row["worktree_status"] if "worktree_status" in keys else "none",
        "project_id": row["project_id"] if "project_id" in keys else None,
    }


def _project_dict(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "name": row["name"] or "",
        "workspace": row["workspace"],
        "repo_url": row["repo_url"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "session_count": int(row["session_count"]) if "session_count" in keys else 0,
    }


def _message_dict(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "parent_id": row["parent_id"],
        "role": row["role"],
        "content": json.loads(row["content_json"] or "[]"),
        "usage": json.loads(row["usage_json"]) if row["usage_json"] else None,
        "status": row["status"],
        "created_at": row["created_at"],
        "item_type": row["item_type"] if "item_type" in keys else "message",
        "meta": json.loads(row["meta_json"] or "{}") if "meta_json" in keys else {},
        "turn_id": row["turn_id"] if "turn_id" in keys else None,
    }


def _item_dict(row: sqlite3.Row) -> dict[str, Any]:
    """一行 → 规范条目的字典（`Item(**d)` 能直接吃）。"""
    meta = json.loads(row["meta_json"] or "{}") if "meta_json" in row.keys() else {}
    return {
        "type": row["item_type"] if "item_type" in row.keys() else "message",
        "role": row["role"],
        "content": json.loads(row["content_json"] or "[]"),
        **meta,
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
        self,
        *,
        session_id: str | None = None,
        title: str | None = None,
        model: str | None = None,
        workspace: str | None = None,
        repo: str | None = None,
        branch: str | None = None,
        base_ref: str | None = None,
        worktree_status: str = "none",
        project_id: str | None = None,
    ) -> dict[str, Any]:
        session_id = session_id or new_id("sess")
        now = utcnow_iso()
        with self._conn:
            self._conn.execute(
                "INSERT INTO sessions"
                " (id, title, model, created_at, updated_at,"
                "  workspace, repo, branch, base_ref, worktree_status, project_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    title or "",
                    model,
                    now,
                    now,
                    workspace,
                    repo,
                    branch,
                    base_ref,
                    worktree_status,
                    project_id,
                ),
            )
        return self.get_session(session_id)  # type: ignore[return-value]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT s.*, (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id)"
            " AS message_count FROM sessions s WHERE s.id = ?",
            (session_id,),
        ).fetchone()
        return _session_dict(row) if row is not None else None

    def list_sessions(
        self, *, cursor: str | None = None, limit: int = 20
    ) -> tuple[list[dict[str, Any]], str | None]:
        """按创建时间倒序返回会话（最新在前），游标分页。"""
        sql = (
            "SELECT s.*, (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id)"
            " AS message_count FROM sessions s"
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
                self._conn.execute(f"UPDATE sessions SET {', '.join(fields)} WHERE id = ?", params)
        return self.get_session(session_id)

    def set_worktree(
        self,
        session_id: str,
        *,
        workspace: str | None = None,
        branch: str | None = None,
        base_ref: str | None = None,
        worktree_status: str | None = None,
    ) -> dict[str, Any] | None:
        """记录 worktree 装配结果（active / degraded / merged）。"""
        if self.get_session(session_id) is None:
            return None
        fields: list[str] = []
        params: list[Any] = []
        if workspace is not None:
            fields.append("workspace = ?")
            params.append(workspace)
        if branch is not None:
            fields.append("branch = ?")
            params.append(branch)
        if base_ref is not None:
            fields.append("base_ref = ?")
            params.append(base_ref)
        if worktree_status is not None:
            fields.append("worktree_status = ?")
            params.append(worktree_status)
        if fields:
            fields.append("updated_at = ?")
            params.append(utcnow_iso())
            params.append(session_id)
            with self._conn:
                self._conn.execute(f"UPDATE sessions SET {', '.join(fields)} WHERE id = ?", params)
        return self.get_session(session_id)

    def delete_session(self, session_id: str) -> bool:
        with self._conn:
            cursor = self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            self._conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM session_events WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM session_context WHERE session_id = ?", (session_id,))
        return cursor.rowcount > 0

    def touch_session(self, session_id: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (utcnow_iso(), session_id),
            )

    # ---------- 项目 ----------

    def create_project(self, *, name: str, workspace: str, repo_url: str) -> dict[str, Any]:
        project_id = new_id("proj")
        now = utcnow_iso()
        with self._conn:
            self._conn.execute(
                "INSERT INTO projects (id, name, workspace, repo_url, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (project_id, name, workspace, repo_url, now, now),
            )
        return self.get_project(project_id)  # type: ignore[return-value]

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM sessions s WHERE s.project_id = p.id)"
            " AS session_count FROM projects p WHERE p.id = ?",
            (project_id,),
        ).fetchone()
        return _project_dict(row) if row is not None else None

    def touch_project(self, project_id: str) -> dict[str, Any] | None:
        now = utcnow_iso()
        with self._conn:
            self._conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
        return self.get_project(project_id)

    def list_projects(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM sessions s WHERE s.project_id = p.id)"
            " AS session_count FROM projects p ORDER BY p.created_at DESC, p.id DESC"
        ).fetchall()
        return [_project_dict(row) for row in rows]

    # ---------- 消息与条目 ----------

    def _next_seq(self, session_id: str) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS last FROM messages WHERE session_id = ?", (session_id,)
        ).fetchone()
        return int(row["last"]) + 1

    def add_item(
        self,
        *,
        session_id: str,
        item_type: str = "message",
        role: str | None = None,
        content: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
        parent_id: str | None = None,
        usage: dict[str, Any] | None = None,
        status: str = "completed",
        message_id: str | None = None,
        turn_id: str | None = None,
    ) -> dict[str, Any]:
        """追加一条会话条目。条目种类由 `item_type` 区分（message / function_call / …）。"""
        ident = message_id or new_id("msg")
        now = utcnow_iso()
        seq = self._next_seq(session_id)
        with self._conn:
            self._conn.execute(
                "INSERT INTO messages"
                " (id, session_id, parent_id, role, content_json, usage_json, status, created_at,"
                "  item_type, meta_json, seq, turn_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    ident,
                    session_id,
                    parent_id,
                    role or "assistant",
                    json.dumps(content or [], ensure_ascii=False),
                    json.dumps(usage, ensure_ascii=False) if usage is not None else None,
                    status,
                    now,
                    item_type,
                    json.dumps(meta or {}, ensure_ascii=False),
                    seq,
                    turn_id,
                ),
            )
        return {
            "id": ident,
            "session_id": session_id,
            "parent_id": parent_id,
            "role": role or "assistant",
            "content": content or [],
            "usage": usage,
            "status": status,
            "created_at": now,
            "item_type": item_type,
            "seq": seq,
            "turn_id": turn_id,
        }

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
        turn_id: str | None = None,
    ) -> dict[str, Any]:
        return self.add_item(
            session_id=session_id,
            item_type="message",
            role=role,
            content=content,
            parent_id=parent_id,
            usage=usage,
            status=status,
            message_id=message_id,
            turn_id=turn_id,
        )

    def list_messages(
        self, *, session_id: str, cursor: str | None = None, limit: int = 100
    ) -> tuple[list[dict[str, Any]], str | None]:
        """按会话内序号升序返回消息，游标分页。"""
        sql = "SELECT * FROM messages WHERE session_id = ?"
        params: list[Any] = [session_id]
        if cursor:
            last_seq, ident = decode_cursor(cursor)
            try:
                seq_value = int(last_seq)
            except ValueError as exc:
                raise InvalidRequest(f"游标非法：{cursor}") from exc
            sql += " AND (seq > ? OR (seq = ? AND id > ?))"
            params += [seq_value, seq_value, ident]
        sql += " ORDER BY seq ASC, id ASC LIMIT ?"
        params.append(limit + 1)
        rows = self._conn.execute(sql, params).fetchall()
        items = [_message_dict(row) for row in rows[:limit]]
        next_cursor = None
        if len(rows) > limit and items:
            last = rows[limit - 1]
            next_cursor = encode_cursor(str(last["seq"]), last["id"])
        return items, next_cursor

    def last_message_id(self, session_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT id FROM messages WHERE session_id = ? ORDER BY seq DESC, id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return row["id"] if row is not None else None

    def history_items(
        self, session_id: str, *, after_seq: int | None = None
    ) -> list[dict[str, Any]]:
        """会话历史条目，按序号升序；用于拼装下一次请求的 items。

        ``after_seq`` 是手动 compaction 的 cutoff：只取 cutoff 之后的新消息，
        之前的旧消息由 compacted_summary 代表。
        """
        sql = "SELECT * FROM messages WHERE session_id = ?"
        params: list[Any] = [session_id]
        if after_seq is not None:
            sql += " AND seq > ?"
            params.append(after_seq)
        sql += " ORDER BY seq ASC, id ASC"
        rows = self._conn.execute(sql, params).fetchall()
        return [_item_dict(row) for row in rows]

    def message_rows(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT seq, id, item_type, role FROM messages WHERE session_id = ? ORDER BY seq ASC, id ASC",
            (session_id,),
        ).fetchall()
        return [
            {"seq": int(row["seq"]), "id": row["id"], "item_type": row["item_type"], "role": row["role"]}
            for row in rows
        ]

    def get_compaction(self, session_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT compacted_through_seq, compacted_summary FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if row is None or row["compacted_through_seq"] is None or not row["compacted_summary"]:
            return None
        return {
            "through_seq": int(row["compacted_through_seq"]),
            "summary": row["compacted_summary"],
        }

    def set_compaction(self, session_id: str, *, summary: str, through_seq: int) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE sessions SET compacted_through_seq = ?, compacted_summary = ?, updated_at = ?"
                " WHERE id = ?",
                (through_seq, summary, utcnow_iso(), session_id),
            )

    # ---------- 质量门缓存 ----------

    def get_gate(self, session_id: str, head_sha: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM quality_gates WHERE session_id = ? AND head_sha = ?",
            (session_id, head_sha),
        ).fetchone()
        if row is None:
            return None
        return {
            "passed": bool(row["passed"]),
            "result": json.loads(row["result_json"] or "{}"),
            "created_at": row["created_at"],
        }

    def save_gate(
        self, session_id: str, head_sha: str, *, passed: bool, result: dict[str, Any]
    ) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO quality_gates (session_id, head_sha, passed, result_json, created_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id, head_sha) DO UPDATE SET passed = excluded.passed,"
                " result_json = excluded.result_json, created_at = excluded.created_at",
                (
                    session_id,
                    head_sha,
                    1 if passed else 0,
                    json.dumps(result, ensure_ascii=False, default=str),
                    utcnow_iso(),
                ),
            )

    # ---------- durable prompt context ----------

    def sync_context(
        self,
        session_id: str,
        entries: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Upsert active runtime/instruction contexts and deactivate stale ones.

        Context is keyed by (kind, source), so a changed file/dir replaces the
        previous baseline instead of appending duplicates on every request.
        """
        now = utcnow_iso()
        desired = {(entry["kind"], entry["source"]) for entry in entries}
        existing = {
            (row["kind"], row["source"]): row
            for row in self._conn.execute(
                "SELECT * FROM session_context WHERE session_id = ?", (session_id,)
            ).fetchall()
        }
        with self._conn:
            for entry in entries:
                kind = str(entry["kind"])
                source = str(entry["source"])
                text = str(entry["text"])
                digest = hashlib.sha1(text.encode("utf-8")).hexdigest()
                order_no = int(entry.get("order", 100))
                row = existing.get((kind, source))
                if row is None:
                    self._conn.execute(
                        "INSERT INTO session_context"
                        " (id, session_id, kind, source, digest, text, order_no, active, created_at, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                        (
                            new_id("ctx"),
                            session_id,
                            kind,
                            source,
                            digest,
                            text,
                            order_no,
                            now,
                            now,
                        ),
                    )
                elif row["digest"] != digest or not row["active"] or row["order_no"] != order_no:
                    self._conn.execute(
                        "UPDATE session_context"
                        " SET digest = ?, text = ?, order_no = ?, active = 1, updated_at = ?"
                        " WHERE id = ?",
                        (digest, text, order_no, now, row["id"]),
                    )
            for key, row in existing.items():
                if key not in desired and row["active"]:
                    self._conn.execute(
                        "UPDATE session_context SET active = 0, updated_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
        return self.list_context(session_id)

    def list_context(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM session_context"
            " WHERE session_id = ? AND active = 1"
            " ORDER BY order_no ASC, source ASC",
            (session_id,),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "session_id": row["session_id"],
                "kind": row["kind"],
                "source": row["source"],
                "digest": row["digest"],
                "text": row["text"],
                "order": row["order_no"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def usage_by_turn(self, session_id: str) -> list[dict[str, Any]]:
        """按 turn 聚合用量（M4-c）：一条助手消息带的是这一轮的总用量。"""
        rows = self._conn.execute(
            "SELECT turn_id, usage_json, created_at FROM messages"
            " WHERE session_id = ? AND usage_json IS NOT NULL AND turn_id IS NOT NULL"
            " ORDER BY seq ASC",
            (session_id,),
        ).fetchall()
        turns: dict[str, dict[str, Any]] = {}
        for row in rows:
            turn_id = str(row["turn_id"])
            bucket = turns.setdefault(
                turn_id,
                {
                    "turn_id": turn_id,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                    "cached_tokens": 0,
                    # 没配价目表时保持空：界面显示「—」，不能假装花了 0 元。
                    "cost_usd": None,
                    "steps": 0,
                    "created_at": row["created_at"],
                },
            )
            try:
                usage = json.loads(row["usage_json"] or "{}")
            except json.JSONDecodeError:
                usage = {}
            for key in ("input_tokens", "output_tokens", "reasoning_tokens", "cached_tokens"):
                bucket[key] += int(usage.get(key) or 0)
            cost = usage.get("cost_usd")
            if cost is not None:
                bucket["cost_usd"] = float(bucket["cost_usd"] or 0.0) + float(cost)
        if turns:
            step_rows = self._conn.execute(
                "SELECT turn_id, COUNT(*) AS steps FROM session_events"
                " WHERE session_id = ? AND type = 'step.end' GROUP BY turn_id",
                (session_id,),
            ).fetchall()
            for row in step_rows:
                bucket = turns.get(str(row["turn_id"]))
                if bucket is not None:
                    bucket["steps"] = int(row["steps"])
        # 按轮次出现顺序（created_at 升序）
        return sorted(turns.values(), key=lambda item: item["created_at"])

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
        self,
        *,
        session_id: str,
        cursor: str | None = None,
        limit: int = 200,
        types: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """按时间升序返回事件流，游标分页；可按事件类型过滤（轨迹只取账本事件）。"""
        sql = "SELECT * FROM session_events WHERE session_id = ?"
        params: list[Any] = [session_id]
        if types:
            placeholders = ",".join("?" for _ in types)
            sql += f" AND type IN ({placeholders})"
            params.extend(types)
        if cursor:
            created_at, ident = decode_cursor(cursor)
            sql += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            params += [created_at, created_at, ident]
        # 同一毫秒落库的行（轨迹事件是批量写）按 seq 排，避免随机 id 打乱账本顺序
        sql += " ORDER BY created_at ASC, seq ASC, id ASC LIMIT ?"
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
            "SELECT * FROM session_events WHERE session_id = ? AND turn_id = ? ORDER BY seq ASC",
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

"""api.v1 的会话与消息存储。

M0 只做线性追加：每条消息的 `parent_id` 指向该会话上一条消息；
消息树（重新生成 / 分支）在 M1 落地。
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import logging
import sqlite3
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

from portico_api_v1_log import (
    DERIVE_VERSION,
    DERIVED_MESSAGES,
    SessionLog,
    SessionLogError,
    _derive,
)

from portico.kernel.context_surface import (
    FACTS_FORMAT_VERSION,
    facts_chars,
    normalize_facts,
)
from portico.kernel.errors import InvalidRequest
from portico.kernel.redaction import redact_item_secrets
from portico.kernel.text_quality import (
    FILLER_PLACEHOLDER_COPY_MIN,
    is_filler_placeholder_line,
)
from portico.kernel.types import Item

#: 折叠占位条目的 vendor 标记（与 kernel/pipeline.py 的 FILLER_COLLAPSED_KIND 同值）。
FILLER_COLLAPSED_KIND = "filler_collapsed"

#: /reset 写入的摘要前缀：这类 legacy 回填必须当硬边界，不能补 reset 之前的 anchors。
RESET_SUMMARY_PREFIX = "上下文已由用户重置"

ROLES = ("system", "user", "assistant", "tool")

#: 状态事件（改名、审批、压缩、停止…）不属于任何一轮生成，统一落在这个合成轮次里。
#: 轨迹页按类型过滤看不到它们；同步通道照常按 stream_seq 推给客户端。
STATE_TURN = "state"

#: 会改变派生历史的状态事件：除了同步流，还必须写进 `session_log_events`。
#: 目前只有回溯一轮（`turn.rewound`）——它把旧轮从模型历史里剔除。
_DERIVATION_STATE_EVENTS = frozenset({"turn.rewound"})

LOGGER = logging.getLogger("portico.api_v1.store")

#: `list_folders(parent_id=...)` 的哨兵：区分「不看层级」和「只看周目录（parent_id is None）」。
_ANY_PARENT = object()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def encode_cursor(moment: str, ident: str) -> str:
    """把 (排序时间, id) 编码成不透明的游标。

    会话列表的排序键是 `updated_at`（最后对话时间）；字段名沿用 `t`，
    所以旧游标（当时存的是 `created_at`）也能解开，不会被当成非法游标。
    """
    raw = json.dumps({"t": moment, "i": ident}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, str]:
    padding = "=" * (-len(cursor) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + padding).decode("utf-8"))
        return str(data["t"]), str(data["i"])
    except (ValueError, KeyError, TypeError, binascii.Error, UnicodeDecodeError) as exc:
        raise InvalidRequest(f"游标非法：{cursor}") from exc


def _like_contains(text: str) -> str:
    """把用户输入包成 SQL LIKE 的「包含」模式，并转义通配符。

    搜索框里的 `%` / `_` 是普通字符，不是通配符：不转义的话搜 `%` 会命中
    全部会话，搜 `_` 会命中任意单字符。
    """
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _arguments_dict(raw: Any) -> dict[str, Any]:
    """工具调用参数：可能是 dict，也可能是模型给的 JSON 字符串。"""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _has_extension(path: str, allowed: set[str]) -> bool:
    lower = path.lower()
    return any(lower.endswith(ext) for ext in allowed)


def _vendor_meta(meta: dict[str, Any]) -> dict[str, Any]:
    vendor = meta.get("vendor")
    if not isinstance(vendor, dict):
        return {}
    inner = vendor.get("meta")
    return inner if isinstance(inner, dict) else {}


def _turn_file_candidates(
    meta: dict[str, Any], call: dict[str, Any]
) -> list[tuple[str, str, int | None, int | None, bool]]:
    """一条工具结果 → (路径, 来源, 增行, 删行, 是否交付) 列表。

    `call` 是配对的调用（call_id 对不上时用结果自带的 name/arguments 兜底）：
    `write`/`edit` 的老结果里可能只有 `meta.path`，更老的可能连这个都没有，
    只能回退到调用参数里的 `path`。
    """
    vendor = meta.get("vendor")
    vendor = vendor if isinstance(vendor, dict) else {}
    status = str(vendor.get("status") or "")
    if status and status not in ("ok", "completed"):
        return []
    inner = _vendor_meta(meta)
    name = str(call.get("name") or meta.get("name") or "")
    added = inner.get("added") if isinstance(inner.get("added"), int) else None
    removed = inner.get("removed") if isinstance(inner.get("removed"), int) else None

    present = inner.get("present")
    if isinstance(present, dict):
        path = present.get("path")
        if isinstance(path, str) and path.strip():
            return [(path.strip(), "present", added, removed, True)]
    if name in ("write", "edit"):
        path = inner.get("path")
        if not (isinstance(path, str) and path.strip()):
            argument = _arguments_dict(call.get("arguments")).get("path")
            path = argument if isinstance(argument, str) else ""
        if path and path.strip():
            return [(path.strip(), name, added, removed, False)]
        return []
    if name == "bash":
        paths = _str_list(inner.get("changed_files")) + _str_list(inner.get("created_files"))
        return [(path, "bash", None, None, False) for path in paths]
    return []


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
        # 归档：folder_id 指向系统建的周目录；两者都为空 = 活跃会话（迁移 017）。
        "folder_id": row["folder_id"] if "folder_id" in keys else None,
        "archived_at": row["archived_at"] if "archived_at" in keys else None,
    }


def _folder_dict(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        # 父目录：None = 周目录（第一层）；否则是某周下的项目目录（第二层）。
        "parent_id": row["parent_id"] if "parent_id" in keys else None,
        # 归属项目；'' = 不属于任何项目的普通对话（周目录这一列恒为 ''）。
        "scope": row["scope"] or "",
        "key": row["key"],
        "label": row["label"],
        "kind": row["kind"] if "kind" in keys else "archive",
        "period_start": row["period_start"] if "period_start" in keys else None,
        "created_at": row["created_at"],
        "session_count": int(row["session_count"]) if "session_count" in keys else 0,
    }


def _project_dict(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    raw_agent = row["agent_json"] if "agent_json" in keys else None
    return {
        "id": row["id"],
        "name": row["name"] or "",
        "workspace": row["workspace"],
        "repo_url": row["repo_url"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "session_count": int(row["session_count"]) if "session_count" in keys else 0,
        # 项目级沙箱覆盖；空字典 = 完全继承全局 agent 段。
        "agent": json.loads(raw_agent) if raw_agent else {},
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
        "seq": int(row["seq"]) if "seq" in keys else 0,
    }


def _first_text(content: list[Any]) -> str:
    """取条目里第一段正文（用户消息摘要用）。"""
    for part in content or []:
        if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
            return str(part["text"]).replace("\n", " ").strip()
    return ""


#: 允许从 `meta_json` 还原到条目上的字段。其余 meta 键（`synthesized` / `reason` /
#: `error` / `markup_redacted` …）只是给人看的，不能覆盖 `type` / `role` / `content`。
_ITEM_META_FIELDS = ("call_id", "name", "arguments", "vendor")


def _item_dict(row: sqlite3.Row) -> dict[str, Any]:
    """一行 → 规范条目的字典（`Item(**d)` 能直接吃）。

    历史实现是 `{type, role, content, **meta}`：任何写入方只要在 meta 里放一个
    `content` / `role`，就会静默改写回放给模型的历史。这里改成白名单展开。
    """
    meta = json.loads(row["meta_json"] or "{}") if "meta_json" in row.keys() else {}
    entry: dict[str, Any] = {
        "type": row["item_type"] if "item_type" in row.keys() else "message",
        "role": row["role"],
        "content": json.loads(row["content_json"] or "[]"),
    }
    if isinstance(meta, dict):
        for field in _ITEM_META_FIELDS:
            if field in meta:
                entry[field] = meta[field]
    return entry


def _is_ephemeral_model_item(item: Item) -> bool:
    """只该给人看、不该回灌模型的条目（单轮预算账单）。"""
    kind = (item.vendor or {}).get("portico.kind")
    return kind == "budget_report"


def _is_filler_collapsed_item(item: Item) -> bool:
    """折叠占位只给人看，不回灌模型。

    三种都算：折叠时打过 `portico.kind=filler_collapsed` 标记的；旧版本折叠后
    只留一句占位、没有标记的（正文恰好就是那句占位）；以及更早版本里模型把
    占位照抄进历史的（一条消息里占位出现 ≥3 次——正常折叠只有 1 次）。
    占位回灌会让模型照抄这句话，越抄越多（线上 sess_af504f650fd04a21）。
    """
    if (item.vendor or {}).get("portico.kind") == FILLER_COLLAPSED_KIND:
        return True
    text = item.text()
    lines = [line for line in text.splitlines() if line.strip()]
    if lines and all(is_filler_placeholder_line(line) for line in lines):
        return True
    return (
        sum(1 for line in lines if is_filler_placeholder_line(line))
        >= FILLER_PLACEHOLDER_COPY_MIN
    )


def _is_empty_assistant_message(row: sqlite3.Row) -> bool:
    """这一行是不是「空助手消息」：正文为空、也没有工具调用。

    失败轮次会落一条这样的助手消息（失败也要让界面看得到），它不带任何信息，
    而且严格厂商（Moonshot/kimi）会因为它直接 400。工具调用条目不算空——
    它们的载荷在 ``arguments`` 里，助手正文本来就是空的。
    """
    keys = row.keys()
    item_type = row["item_type"] if "item_type" in keys else "message"
    if item_type != "message" or row["role"] != "assistant":
        return False
    try:
        content = json.loads(row["content_json"] or "[]")
    except (TypeError, ValueError):
        return False
    if not isinstance(content, list):
        return False
    for part in content:
        if not isinstance(part, dict):
            continue
        if (part.get("text") or "").strip():
            return False
        if part.get("url") or part.get("data"):
            return False
    return True


def _event_dict(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    raw_stream = row["stream_seq"] if "stream_seq" in keys else None
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "turn_id": row["turn_id"],
        "seq": int(row["seq"]),
        # 会话级游标：迁移 010 之前落库的老行可能为空，按 0 处理（只会多读一遍）
        "stream_seq": int(raw_stream) if raw_stream is not None else 0,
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


def _event_type_for(item_type: str, role: str) -> str:
    """条目种类 → 日志事件类型（派生历史的唯一依据）。"""
    if item_type == "function_call":
        return "tool/call"
    if item_type == "function_call_output":
        return "tool/result"
    if role == "user":
        return "user/message"
    if role == "system":
        return "system/message"
    return "assistant/message"


def _derive_messages(events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """`derive_messages` 的带 skipped 版本（重建时要记日志）。"""
    return _derive(events)


class _SurfaceConflict(Exception):
    """surface 的 CAS 失败：事务回滚，不切换 checkpoint / cutoff。"""


class SessionStore:
    """会话与消息的读写。所有方法都是同步的，调用点不得在事务中 await。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        #: 会话日志（真源）+ 派生（`messages` 是它的投影）。阶段 5 起历史只有一个来源。
        self.log = SessionLog(conn)
        #: 写入后的通知钩子 `on_append(session_id)`：同步调用，实现方只许 `set()`
        #: 若干 `asyncio.Event`，绝不能 await（本类所有方法都在事务里同步执行）。
        self.on_append: Callable[[str], None] | None = None

    def _notify(self, session_id: str) -> None:
        """写入后叫醒订阅者；钩子出错不能影响写入。"""
        hook = self.on_append
        if hook is None:
            return
        try:
            hook(session_id)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("会话写入通知失败：%s", exc)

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
        self,
        *,
        cursor: str | None = None,
        limit: int = 20,
        q: str | None = None,
        folder_id: str | None = None,
        archived: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """按最后对话时间倒序返回会话（最新在前），游标分页。

        缺省只返回**活跃**会话（`archived_at IS NULL`），归档的进周目录、
        由 `folder_id` 单独取。给了 `q` 时只返回命中的会话：标题包含，或该
        会话任意一条消息的正文（`content_json`）包含。去空白后为空视为不传。
        """
        query = (q or "").strip()
        sql = (
            "SELECT s.*, (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id)"
            " AS message_count FROM sessions s"
        )
        params: list[Any] = []
        conditions: list[str] = []
        if folder_id:
            conditions.append("s.folder_id = ?")
            params.append(folder_id)
        elif archived:
            conditions.append("s.archived_at IS NOT NULL")
        else:
            conditions.append("s.archived_at IS NULL")
        if cursor:
            # 游标里的 t 是排序键（最后对话时间）——旧游标是 created_at，
            # 升级那一刻最多让「继续翻页」定位偏一次，不会丢会话。
            updated_at, ident = decode_cursor(cursor)
            conditions.append("(s.updated_at < ? OR (s.updated_at = ? AND s.id < ?))")
            params += [updated_at, updated_at, ident]
        if query:
            pattern = _like_contains(query)
            conditions.append(
                "(s.title LIKE ? ESCAPE '\\' OR EXISTS ("
                " SELECT 1 FROM messages m WHERE m.session_id = s.id"
                " AND m.content_json LIKE ? ESCAPE '\\'))"
            )
            params += [pattern, pattern]
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY s.updated_at DESC, s.id DESC LIMIT ?"
        params.append(limit + 1)
        rows = self._conn.execute(sql, params).fetchall()
        items = [_session_dict(row) for row in rows[:limit]]
        next_cursor = None
        if len(rows) > limit and items:
            last = items[-1]
            next_cursor = encode_cursor(last["updated_at"], last["id"])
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

    def set_session_env(self, session_id: str, payload: dict[str, Any] | None) -> None:
        """记录会话接到的共享环境（root/代际/变量）；None = 清除。"""
        with self._conn:
            self._conn.execute(
                "UPDATE sessions SET env_json = ? WHERE id = ?",
                (None if payload is None else json.dumps(payload, ensure_ascii=False, default=str), session_id),
            )

    def session_env(self, session_id: str) -> dict[str, Any] | None:
        """读会话的共享环境快照；没有 / 解析失败都返回 None。"""
        row = self._conn.execute(
            "SELECT env_json FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if row is None or not row["env_json"]:
            return None
        try:
            data = json.loads(row["env_json"])
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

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
            # 收件箱的真相在 session_events（上面已删）；投影表跟着清掉。
            self._conn.execute("DELETE FROM inbox_projection WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM quality_gates WHERE session_id = ?", (session_id,))
            self._conn.execute(
                "DELETE FROM session_auto_resume WHERE session_id = ?", (session_id,)
            )
        return cursor.rowcount > 0

    def touch_session(self, session_id: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (utcnow_iso(), session_id),
            )

    # ---------- 目录（归档） ----------

    def create_folder(
        self,
        *,
        scope: str,
        key: str,
        label: str,
        kind: str = "archive",
        period_start: str | None = None,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        """建一个目录（**只给系统归档用**：没有对外的新建目录接口）。

        两层结构：`parent_id=None` 建周目录（第一层），给了 `parent_id` 建某周下的
        项目目录（第二层）。`scope` 是归属项目 id；'' 表示不属于任何项目的普通对话
        （子目录里显示成「普通对话」，周目录这一列恒为 ''）。

        重复调用是幂等的：周目录按 key 唯一，项目目录按 (parent_id, scope) 唯一，
        已存在就直接返回那一行。所以每周的归档任务重跑、补跑都不会造出重复目录。

        周目录不属于任何项目（`scope` 必须是 ''）：传了项目 id 说明调用方把它当成了
        项目目录，直接报错，免得悄悄丢项目归属。
        """
        if parent_id is None and scope:
            raise ValueError(f"周目录不属于项目，不能带 scope={scope!r}：{key}")
        now = utcnow_iso()
        with self._conn:
            if parent_id is None:
                self._conn.execute(
                    "INSERT INTO session_folders"
                    " (id, parent_id, scope, key, label, kind, period_start, created_at)"
                    " VALUES (?, NULL, '', ?, ?, ?, ?, ?)"
                    " ON CONFLICT(key) WHERE parent_id IS NULL DO NOTHING",
                    (new_id("fold"), key, label, kind, period_start, now),
                )
            else:
                self._conn.execute(
                    "INSERT INTO session_folders"
                    " (id, parent_id, scope, key, label, kind, period_start, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(parent_id, scope) WHERE parent_id IS NOT NULL DO NOTHING",
                    (new_id("fold"), parent_id, scope, key, label, kind, period_start, now),
                )
        if parent_id is None:
            sql = "FROM session_folders f WHERE f.parent_id IS NULL AND f.key = ?"
            params: tuple[Any, ...] = (key,)
        else:
            sql = "FROM session_folders f WHERE f.parent_id = ? AND f.scope = ?"
            params = (parent_id, scope)
        row = self._conn.execute(
            "SELECT f.*, (SELECT COUNT(*) FROM sessions s WHERE s.folder_id = f.id)"
            " AS session_count " + sql,
            params,
        ).fetchone()
        if row is None:  # pragma: no cover - 插入后立刻查不到只可能是库被删了
            raise RuntimeError(f"目录写入失败：{scope}/{key}")
        return _folder_dict(row)

    def get_folder(self, folder_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT f.*, (SELECT COUNT(*) FROM sessions s WHERE s.folder_id = f.id)"
            " AS session_count FROM session_folders f WHERE f.id = ?",
            (folder_id,),
        ).fetchone()
        return _folder_dict(row) if row is not None else None

    def list_folders(
        self, *, scope: str | None = None, parent_id: Any = _ANY_PARENT
    ) -> list[dict[str, Any]]:
        """列出目录（含会话数），新的在前。

        两层结构：`parent_id=None` 只列**周目录**（第一层），传某个周目录 id 只列它
        下面的**项目目录**（第二层），不传则列全部（前端一次拿完自己拼树）。
        `scope` 给了就再按项目过滤。
        """
        sql = (
            "SELECT f.*, (SELECT COUNT(*) FROM sessions s WHERE s.folder_id = f.id)"
            " AS session_count FROM session_folders f"
        )
        params: list[Any] = []
        conditions: list[str] = []
        if parent_id is not _ANY_PARENT:
            if parent_id is None:
                conditions.append("f.parent_id IS NULL")
            else:
                conditions.append("f.parent_id = ?")
                params.append(parent_id)
        if scope is not None:
            conditions.append("f.scope = ?")
            params.append(scope)
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY f.period_start DESC, f.created_at DESC, f.id DESC"
        return [_folder_dict(row) for row in self._conn.execute(sql, params).fetchall()]

    def list_unarchived_sessions(self) -> list[dict[str, Any]]:
        """还没归档的会话（id / project_id / updated_at），给每周归档任务分工。"""
        rows = self._conn.execute(
            "SELECT id, project_id, updated_at FROM sessions WHERE archived_at IS NULL"
            " ORDER BY updated_at ASC, id ASC"
        ).fetchall()
        return [
            {
                "id": row["id"],
                "project_id": row["project_id"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def archive_session(self, session_id: str, folder_id: str, *, archived_at: str) -> bool:
        """把一个会话放进目录（幂等：重复归档只更新目录与时间）。"""
        with self._conn:
            cur = self._conn.execute(
                "UPDATE sessions SET folder_id = ?, archived_at = ? WHERE id = ?",
                (folder_id, archived_at, session_id),
            )
        return cur.rowcount > 0

    def archive_sessions(
        self, folder_id: str, session_ids: list[str], *, archived_at: str
    ) -> int:
        """一次把一批会话放进同一个目录（每周归档按「项目 + 周」分组后调用）。"""
        if not session_ids:
            return 0
        count = 0
        with self._conn:
            for session_id in session_ids:
                cur = self._conn.execute(
                    "UPDATE sessions SET folder_id = ?, archived_at = ? WHERE id = ?",
                    (folder_id, archived_at, session_id),
                )
                count += cur.rowcount
        return count

    def unarchive_session(self, session_id: str) -> bool:
        """把会话移出归档、变回活跃会话（用户重新对话时调用）。

        返回是否真的从归档里移出来过：调用方据此决定要不要刷新列表。
        """
        with self._conn:
            cur = self._conn.execute(
                "UPDATE sessions SET folder_id = NULL, archived_at = NULL, updated_at = ?"
                " WHERE id = ? AND (folder_id IS NOT NULL OR archived_at IS NOT NULL)",
                (utcnow_iso(), session_id),
            )
        return cur.rowcount > 0

    def prune_empty_folders(self) -> int:
        """删掉空的归档目录，返回删掉的个数。

        两级结构要**自底向上**清：先把没有会话的项目目录删掉，再把因此变空的周目录
        删掉（否则周目录里还挂着刚删完子目录，看起来永远不空）。只用一条 SQL 也能写
        （子目录先没会话、父目录再没子目录），但分两步读起来更直白。
        """
        removed = 0
        with self._conn:
            cur = self._conn.execute(
                "DELETE FROM session_folders"
                " WHERE kind = 'archive' AND parent_id IS NOT NULL"
                " AND NOT EXISTS"
                " (SELECT 1 FROM sessions s WHERE s.folder_id = session_folders.id)"
            )
            removed += cur.rowcount
            cur = self._conn.execute(
                "DELETE FROM session_folders"
                " WHERE kind = 'archive' AND parent_id IS NULL"
                " AND NOT EXISTS"
                " (SELECT 1 FROM session_folders c WHERE c.parent_id = session_folders.id)"
                " AND NOT EXISTS"
                " (SELECT 1 FROM sessions s WHERE s.folder_id = session_folders.id)"
            )
            removed += cur.rowcount
        return removed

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
        # 只数活跃会话：侧栏项目行显示的数字要和它下面列出来的行数一致，
        # 归档进周目录的会话已经不在这个列表里了。
        row = self._conn.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM sessions s WHERE s.project_id = p.id"
            " AND s.archived_at IS NULL) AS session_count FROM projects p WHERE p.id = ?",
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
            "SELECT p.*, (SELECT COUNT(*) FROM sessions s WHERE s.project_id = p.id"
            " AND s.archived_at IS NULL) AS session_count FROM projects p"
            " ORDER BY p.created_at DESC, p.id DESC"
        ).fetchall()
        return [_project_dict(row) for row in rows]

    def delete_project(self, project_id: str) -> bool:
        """删除项目（主要给创建回滚用；不级联删会话，调用方自己保证）。"""
        with self._conn:
            cur = self._conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        return cur.rowcount > 0

    def set_project_agent(self, project_id: str, agent: dict[str, Any]) -> dict[str, Any] | None:
        """整体替换项目的沙箱覆盖（`{}` = 回到完全继承全局）。"""
        if self.get_project(project_id) is None:
            return None
        payload = json.dumps(agent or {}, ensure_ascii=False, sort_keys=True)
        now = utcnow_iso()
        with self._conn:
            self._conn.execute(
                "UPDATE projects SET agent_json = ?, updated_at = ? WHERE id = ?",
                (payload if agent else None, now, project_id),
            )
        return self.get_project(project_id)

    def project_agent(self, project_id: str) -> dict[str, Any]:
        """只取覆盖（不算继承），给执行侧按会话解析用；未知项目返回空覆盖。"""
        project = self.get_project(project_id)
        if project is None:
            return {}
        return dict(project.get("agent") or {})

    def session_project_agent(self, session_id: str) -> dict[str, Any]:
        """会话所属项目的沙箱覆盖；普通会话（无 project_id）返回空覆盖。

        每次工具调用都要问一次，所以只走一条 join 而不是 `get_project` 的
        计数子查询——审批判定在热路径上。

        **派生会话要回溯到根会话**：子 Agent 与图节点的子上下文用
        `sess_x/subagent/<id>`、`sess_x/node/<node>/...` 这种派生 id，它们在
        `sessions` 表里没有行。只按原样查会让它们拿到空覆盖 = 完全继承全局，
        于是在受限项目里派生的子 Agent 反而比父会话更宽松——那正是沙箱要防的事。
        这里沿 `/` 逐级回退，直到找到真实会话为止（子 Agent 里再派生子 Agent
        也能一路回溯到根）。
        """
        candidate = session_id
        while candidate:
            row = self._conn.execute(
                "SELECT p.agent_json AS agent_json FROM sessions s"
                " JOIN projects p ON p.id = s.project_id WHERE s.id = ?",
                (candidate,),
            ).fetchone()
            if row is not None:
                if not row["agent_json"]:
                    return {}
                try:
                    payload = json.loads(row["agent_json"])
                except (TypeError, ValueError):
                    return {}
                return payload if isinstance(payload, dict) else {}
            head, sep, _ = candidate.rpartition("/")
            if not sep:
                return {}
            candidate = head
        return {}

    # ---------- 消息与条目 ----------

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
        rpc_id: str | None = None,
    ) -> dict[str, Any]:
        """追加一条会话条目。条目种类由 `item_type` 区分（message / function_call / …）。

        阶段 5 起 `messages` 是**派生投影**：这里先往 `session_log_events` 追加一条
        语义事件（唯一真源），再把它物化成一行 `messages`。读取方不用改，
        但任何直接写 `messages` 的旁路都不再有——历史只有一个来源。
        """
        ident = message_id or new_id("msg")
        now = utcnow_iso()
        resolved_role = role or "assistant"
        event_type = _event_type_for(item_type, resolved_role)
        payload = {
            "item_id": ident,
            "role": resolved_role,
            "content": content or [],
            "meta": meta or {},
            "parent_id": parent_id,
            "usage": usage,
            "status": status,
        }
        if item_type in ("function_call", "function_call_output"):
            payload["call_id"] = (meta or {}).get("call_id")
            payload["name"] = (meta or {}).get("name")
            payload["arguments"] = (meta or {}).get("arguments")
            if item_type == "function_call_output":
                vendor = (meta or {}).get("vendor")
                if vendor is not None:
                    payload["vendor"] = vendor
                parts = content or []
                if len(parts) == 1 and parts[0].get("type") == "text":
                    payload["output"] = parts[0].get("text", "")

        # 写日志（判据 13）：这次写入要在租约保护下完成。调用方（一轮生成）
        # 通常已经持着整轮的租约，此时 `lease()` 是同 owner 重入、不重复取；
        # 没有租约的旁路写入则在这里取一把**短租约**——别人持着就抛
        # `WriterConflict`，不会静默乱序。租约的「查+取」在同一个事务里，
        # 不存在先查后取的竞态。
        # 复用当前已持有的 owner（`self.log._owner`）：整轮租约期间逐条落库时
        # 内层取的是同一把租约，不会自撞（同 owner 重入）；没有外层租约的旁路
        # 写入则取一把自己的短租约。
        with self.log.lease(session_id, owner=self.log.current_owner):
            event = self.log.append(
                session_id=session_id,
                turn_id=turn_id or STATE_TURN,
                type=event_type,
                payload=payload,
                rpc_id=rpc_id,
            )

        entry = dict(payload)
        entry.update(
            {
                "id": ident,
                "session_id": session_id,
                "item_type": item_type,
                "seq": event["log_seq"],
                "created_at": now,
                "turn_id": turn_id,
            }
        )
        self._materialize(entry)
        self._notify(session_id)
        return entry

    def _materialize(self, entry: dict[str, Any]) -> None:
        """把一条派生条目写进 `messages`（派生投影；可被 `rebuild_messages` 覆盖）。"""
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO messages"
                " (id, session_id, parent_id, role, content_json, usage_json, status, created_at,"
                "  item_type, meta_json, seq, turn_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry["id"],
                    entry["session_id"],
                    entry.get("parent_id"),
                    entry.get("role") or "assistant",
                    json.dumps(entry.get("content") or [], ensure_ascii=False),
                    json.dumps(entry.get("usage"), ensure_ascii=False)
                    if entry.get("usage") is not None
                    else None,
                    entry.get("status") or "completed",
                    entry["created_at"],
                    entry.get("item_type") or "message",
                    json.dumps(entry.get("meta") or {}, ensure_ascii=False),
                    int(entry.get("seq") or 0),
                    entry.get("turn_id"),
                ),
            )

    def rebuild_messages(self, session_id: str) -> int:
        """按日志全量重建 `messages` 派生投影，返回行数。

        派生器版本不符或投影缺失时由 `ensure_derived` 触发（判据 12）。
        派生失败只跳行，不会因为一条坏事件让整个会话不可用。
        """
        events = self.log.events(session_id)
        messages, skipped = _derive_messages(events)
        with self._conn:
            self._conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            for message in messages:
                message["session_id"] = session_id
                self._conn.execute(
                    "INSERT OR REPLACE INTO messages"
                    " (id, session_id, parent_id, role, content_json, usage_json, status,"
                    "  created_at, item_type, meta_json, seq, turn_id)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        message["id"],
                        session_id,
                        message.get("parent_id"),
                        message.get("role") or "assistant",
                        json.dumps(message.get("content") or [], ensure_ascii=False),
                        json.dumps(message.get("usage"), ensure_ascii=False)
                        if message.get("usage") is not None
                        else None,
                        message.get("status") or "completed",
                        message.get("created_at") or utcnow_iso(),
                        message.get("item_type") or "message",
                        json.dumps(message.get("meta") or {}, ensure_ascii=False),
                        int(message.get("seq") or 0),
                        message.get("turn_id"),
                    ),
                )
        self.log.mark_derived(
            session_id=session_id,
            name=DERIVED_MESSAGES,
            version=DERIVE_VERSION,
            row_count=len(messages),
        )
        if skipped:
            LOGGER.warning("会话 %s 重建派生投影时跳过 %s 条坏事件", session_id, len(skipped))
        self._notify(session_id)
        return len(messages)

    def ensure_derived(self, session_id: str) -> None:
        """派生投影版本不符或缺失时删除重建（判据 12）。"""
        if self.log.needs_rebuild(session_id):
            self.rebuild_messages(session_id)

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
        rpc_id: str | None = None,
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
            rpc_id=rpc_id,
        )

    def list_messages(
        self,
        *,
        session_id: str,
        cursor: str | None = None,
        before: str | None = None,
        limit: int = 100,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """返回一页消息（始终按 seq 升序返回）。

        - 不带游标：返回**最新**一页——聊天界面的默认行为。会话超过一页时，
          `next_cursor` 指向更早的一页（向前翻页）。
        - `before=<cursor>`：返回该游标之前（更早）的一页，同样返回新的 `next_cursor`。
        - `cursor=<cursor>`：旧的向后分页（从最早一条往后走），保留给脚本/兼容用。

        之前的实现「不带游标就从最早一条开始」，导致超过 limit 条的会话永远看不到
        最新消息（包括本轮回答），界面停在最老的一页。
        """
        page_cursor = before or cursor
        backwards = True
        if page_cursor:
            try:
                seq_value = int(decode_cursor(page_cursor)[0])
            except ValueError as exc:
                raise InvalidRequest(f"游标非法：{page_cursor}") from exc
            last_seq, ident = decode_cursor(page_cursor)
            sql = "SELECT * FROM messages WHERE session_id = ? AND (seq < ? OR (seq = ? AND id < ?))"
            params: list[Any] = [session_id, seq_value, seq_value, ident]
            if cursor is not None and before is None:
                # 旧语义：cursor 表示「这条之后」，用于从旧到新翻。
                sql = "SELECT * FROM messages WHERE session_id = ? AND (seq > ? OR (seq = ? AND id > ?))"
                backwards = False
        else:
            sql = "SELECT * FROM messages WHERE session_id = ?"
            params = [session_id]
        direction = "DESC" if backwards else "ASC"
        sql += f" ORDER BY seq {direction}, id {direction} LIMIT ?"
        params.append(limit + 1)
        rows = self._conn.execute(sql, params).fetchall()
        page = rows[:limit]
        if backwards:
            page = list(reversed(page))
        items = [_message_dict(row) for row in page]
        next_cursor = None
        if len(rows) > limit and page:
            edge = page[0] if backwards else page[-1]
            next_cursor = encode_cursor(str(edge["seq"]), edge["id"])
        return items, next_cursor

    def list_turns(self, *, session_id: str, limit: int = 500) -> list[dict[str, Any]]:
        """整会话的轮次索引（不依赖消息分页）。

        之前的轮次列表由前端从「已加载的消息」里推出来：一旦只加载了最新一页，
        更早的轮次就不存在，既无法跳转、编号也会从 1 重新开始。这里直接从库里
        按 turn_id 聚合，index 是全会话的 1-based 序号。

        合成轮次 `STATE_TURN`（`state`）不算：它装的是不属于任何一轮的旁路
        消息（比如等确认等到超时的工具输出），对话里根本不渲染。把它算进编号
        会让它之后每一轮的「第 N 轮」都跳号，也让它占掉用量页的一行。
        """
        groups = self._conn.execute(
            "SELECT turn_id, MIN(seq) AS first_seq, MAX(seq) AS last_seq,"
            " COUNT(*) AS message_count, MIN(created_at) AS created_at"
            " FROM messages WHERE session_id = ? AND turn_id IS NOT NULL AND turn_id != ''"
            "   AND turn_id != ?"
            " GROUP BY turn_id ORDER BY first_seq ASC LIMIT ?",
            (session_id, STATE_TURN, limit),
        ).fetchall()
        if not groups:
            return []
        texts: dict[str, str] = {}
        users = self._conn.execute(
            "SELECT turn_id, content_json FROM messages"
            " WHERE session_id = ? AND role = 'user' ORDER BY seq ASC",
            (session_id,),
        ).fetchall()
        for row in users:
            turn_id = row["turn_id"] or ""
            if turn_id and turn_id not in texts:
                texts[turn_id] = _first_text(json.loads(row["content_json"] or "[]"))
        statuses: dict[str, str] = {}
        assistants = self._conn.execute(
            "SELECT turn_id, status FROM messages"
            " WHERE session_id = ? AND role = 'assistant' ORDER BY seq ASC",
            (session_id,),
        ).fetchall()
        for row in assistants:
            turn_id = row["turn_id"] or ""
            if turn_id:
                statuses[turn_id] = str(row["status"] or "completed")
        items: list[dict[str, Any]] = []
        for index, row in enumerate(groups, start=1):
            turn_id = row["turn_id"]
            summary = texts.get(turn_id, "")
            items.append(
                {
                    "turn_id": turn_id,
                    "index": index,
                    "first_seq": int(row["first_seq"]),
                    "last_seq": int(row["last_seq"]),
                    "message_count": int(row["message_count"]),
                    "status": statuses.get(turn_id, "completed"),
                    "first_user_text": (summary[:80] + "…") if len(summary) > 80 else summary,
                    "created_at": row["created_at"],
                }
            )
        return items

    def list_turn_files(
        self,
        *,
        session_id: str,
        extensions: list[str] | None = None,
        turns: list[str] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """按轮汇总产出文件（整会话聚合，不依赖消息分页）。

        前端原来的做法是从**已加载的那一页**消息里推「本轮产出」，于是只有最新
        一页覆盖到的轮次才有卡片——长会话里前面的轮次看起来像什么都没产出。
        这里直接从库里按 turn_id 聚合，与 `list_turns` 用同一份数据源。

        口径（与前端 `turnFiles.ts` 一致）：

        - 只认成功（`vendor.status` 为 ok/completed，或缺省）的工具结果；
        - `present` 取 `vendor.meta.present.path`，`write`/`edit` 取
          `vendor.meta.path`（缺失时退回调用参数里的 `path`）；
        - `bash` 取结果快照里的 `changed_files` / `created_files`——脚本生成的
          产物（`python3 x.py --out a.html`、重定向、heredoc）根本不经写工具；
        - 同一轮同一路径只留一条：presented > 写工具 > bash；
        - `deleted_files` 不算产出（既不能预览也不能下载）；
        - 敏感路径（`.env` / `*.pem` / `id_rsa` / `.git/` …，与内核
          `is_sensitive_path` 同一套规则）不列，否则是一张点开就报错的卡片；
        - `extensions` 非空时只保留这些后缀（小写、带点），空/None = 不过滤。
        """
        from portico.kernel.fs import is_sensitive_path

        allowed = {ext.lower() for ext in (extensions or []) if ext}
        wanted = set(turns) if turns else None
        rows = self._conn.execute(
            "SELECT turn_id, item_type, meta_json FROM messages"
            " WHERE session_id = ? AND item_type IN ('function_call', 'function_call_output')"
            " AND turn_id IS NOT NULL AND turn_id != '' ORDER BY seq ASC",
            (session_id,),
        ).fetchall()
        calls: dict[str, dict[str, Any]] = {}
        by_turn: dict[str, list[dict[str, Any]]] = {}
        indexed: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            turn_id = str(row["turn_id"])
            if wanted is not None and turn_id not in wanted:
                continue
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except ValueError:
                continue
            if not isinstance(meta, dict):
                continue
            call_id = str(meta.get("call_id") or "")
            if row["item_type"] == "function_call":
                calls[call_id] = {
                    "name": str(meta.get("name") or ""),
                    "arguments": _arguments_dict(meta.get("arguments")),
                }
                continue
            call = calls.get(call_id) or {
                "name": str(meta.get("name") or ""),
                "arguments": _arguments_dict(meta.get("arguments")),
            }
            for path, source, added, removed, presented in _turn_file_candidates(meta, call):
                if is_sensitive_path(path):
                    continue
                if allowed and not _has_extension(path, allowed):
                    continue
                key = (turn_id, path)
                existing = indexed.get(key)
                if existing is not None:
                    if presented:
                        existing["presented"] = True
                        existing["source"] = "present"
                    elif source != "bash" and existing["source"] == "bash":
                        existing["source"] = source
                    if added is not None:
                        existing["added"] = added
                    if removed is not None:
                        existing["removed"] = removed
                    continue
                entry = {
                    "path": path,
                    "name": path.rsplit("/", 1)[-1] or path,
                    "source": "present" if presented else source,
                    "presented": presented,
                    "added": added,
                    "removed": removed,
                }
                indexed[key] = entry
                by_turn.setdefault(turn_id, []).append(entry)
        return by_turn

    # ---------- 自动续跑（对齐 DSH session-auto-resume） ----------

    def set_resume_marker(
        self, *, session_id: str, turn_id: str, title: str = ""
    ) -> None:
        now = utcnow_iso()
        with self._conn:
            self._conn.execute(
                "INSERT INTO session_auto_resume"
                " (session_id, turn_id, title, opened_at, awaiting_decision)"
                " VALUES (?, ?, ?, ?, 0)"
                " ON CONFLICT(session_id) DO UPDATE SET"
                " turn_id=excluded.turn_id, title=excluded.title,"
                " opened_at=excluded.opened_at, awaiting_decision=0",
                (session_id, turn_id, title, now),
            )

    def update_resume_marker_title(self, session_id: str, title: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE session_auto_resume SET title = ? WHERE session_id = ?",
                (title, session_id),
            )

    def delete_resume_marker(self, session_id: str) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM session_auto_resume WHERE session_id = ?", (session_id,)
            )

    def set_resume_marker_decision(self, session_id: str, awaiting: bool) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE session_auto_resume SET awaiting_decision = ? WHERE session_id = ?",
                (1 if awaiting else 0, session_id),
            )

    def list_resume_markers(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM session_auto_resume ORDER BY opened_at ASC"
        ).fetchall()
        return [
            {
                "session_id": row["session_id"],
                "turn_id": row["turn_id"],
                "title": row["title"],
                "opened_at": row["opened_at"],
                "awaiting_decision": bool(row["awaiting_decision"]),
            }
            for row in rows
        ]

    def has_user_cancel(self, session_id: str, request_id: str) -> bool:
        """这台会话里是否有人工 `/chat/stop` 留下的 turn.cancelled。"""
        row = self._conn.execute(
            "SELECT 1 FROM session_events WHERE session_id = ? AND type = 'turn.cancelled'"
            " AND json_extract(payload_json, '$.request_id') = ? LIMIT 1",
            (session_id, request_id),
        ).fetchone()
        return row is not None

    def get_resume_marker(self, session_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM session_auto_resume WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            return None
        return {
            "session_id": row["session_id"],
            "turn_id": row["turn_id"],
            "title": row["title"],
            "opened_at": row["opened_at"],
            "awaiting_decision": bool(row["awaiting_decision"]),
        }

    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM auto_resume_meta WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO auto_resume_meta (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def create_resume_run(
        self,
        *,
        run_id: str,
        started_at: str,
        previous_settled: bool,
        items: list[dict[str, Any]],
    ) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO auto_resume_runs"
                " (id, started_at, previous_settled, items_json)"
                " VALUES (?, ?, ?, ?)",
                (
                    run_id,
                    started_at,
                    1 if previous_settled else 0,
                    json.dumps(items, ensure_ascii=False),
                ),
            )

    def update_resume_run(
        self,
        run_id: str,
        *,
        items: list[dict[str, Any]] | None = None,
        closed_at: str | None = None,
    ) -> None:
        fields = []
        params: list[Any] = []
        if items is not None:
            fields.append("items_json = ?")
            params.append(json.dumps(items, ensure_ascii=False))
        if closed_at is not None:
            fields.append("closed_at = ?")
            params.append(closed_at)
        if not fields:
            return
        params.append(run_id)
        with self._conn:
            self._conn.execute(
                f"UPDATE auto_resume_runs SET {', '.join(fields)} WHERE id = ?",
                params,
            )

    def list_resume_runs(self, *, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM auto_resume_runs ORDER BY started_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "started_at": row["started_at"],
                "previous_settled": bool(row["previous_settled"]),
                "closed_at": row["closed_at"],
                "items": json.loads(row["items_json"] or "[]"),
            }
            for row in rows
        ]

    # ---------- 收件箱事件（对齐 DSH inbox） ----------

    def inbox_events(self, session_id: str) -> list[dict[str, Any]]:
        """一个会话的全部 `agent/inbox/*` 事件，按 stream_seq 升序、载荷原样返回。

        折叠需要完整载荷（`list_events` 会把长文本截断，不能用来重建队列）。
        """
        rows = self._conn.execute(
            "SELECT * FROM session_events WHERE session_id = ? AND type LIKE 'agent/inbox/%'"
            " ORDER BY stream_seq ASC",
            (session_id,),
        ).fetchall()
        return [_event_dict(row) for row in rows]

    def legacy_inbox_rows(self) -> list[dict[str, Any]] | None:
        """旧 `session_inbox` 表里的存量行；表已经不存在时返回 None。"""
        exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_inbox'"
        ).fetchone()
        if not exists:
            return None
        rows = self._conn.execute(
            "SELECT * FROM session_inbox ORDER BY session_id ASC, seq ASC"
        ).fetchall()
        return [dict(row) for row in rows]

    def clear_legacy_inbox(self) -> None:
        """清空旧收件箱表（迁移完成后调用；表本身保留，便于回滚到上一版）。"""
        with self._conn:
            self._conn.execute("DELETE FROM session_inbox")

    @contextlib.contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """一个事务：收件箱投影按事件整体覆盖时用。"""
        with self._conn:
            yield self._conn

    def message_stats(self, session_id: str) -> tuple[int, str | None]:
        """消息条数与最后一轮的 turn_id（前端据此判断有没有新内容）。"""
        row = self._conn.execute(
            "SELECT COUNT(*) AS total, MAX(seq) AS last_seq FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        total = int(row["total"] or 0) if row is not None else 0
        last_turn = None
        if row is not None and row["last_seq"] is not None:
            last = self._conn.execute(
                "SELECT turn_id FROM messages WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            last_turn = last["turn_id"] if last is not None else None
        return total, last_turn

    def append_state_event(
        self, *, session_id: str, type: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """追加一条状态事件（改名、审批、压缩、停止…）。

        这类事件不属于某轮生成，落在合成轮次 `STATE_TURN`；同步通道一视同仁地
        按 stream_seq 推给客户端，轨迹页因为按类型过滤看不到它们。

        少数状态事件会**改变派生历史**（目前只有 `turn.rewound`：回溯一轮后
        旧轮消息必须从模型历史里消失）。这类事件除了进同步流，还要写进
        `session_log_events`（派生的唯一真源），否则重建投影时看不到回溯。
        """
        event = self.append_event(
            session_id=session_id, turn_id=STATE_TURN, seq=None, type=type, payload=payload
        )
        if type in _DERIVATION_STATE_EVENTS:
            with self.log.lease(session_id, owner=self.log.current_owner):
                self.log.append(
                    session_id=session_id,
                    turn_id=STATE_TURN,
                    type=type,
                    payload=payload,
                )
        return event

    def latest_stream_seq(self, session_id: str, *, types: list[str] | None = None) -> int:
        """会话最新一行事件的 stream_seq（带 `types` 时只看这些类型）。

        同步流的游标是「按 wanted 类型过滤后」的序号，判断「还有没有积压」必须
        用同一套过滤，否则尾部只要剩一行 `turn.end` 这类不透传的轨迹事件，游标
        就永远追不上，长连接会退化成空转。
        """
        sql = "SELECT COALESCE(MAX(stream_seq), 0) FROM session_events WHERE session_id = ?"
        params: list[Any] = [session_id]
        if types:
            placeholders = ",".join("?" for _ in types)
            sql += f" AND type IN ({placeholders})"
            params.extend(types)
        row = self._conn.execute(sql, params).fetchone()
        return int(row[0])

    def events_after(
        self,
        session_id: str,
        *,
        after: int,
        limit: int = 500,
        types: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """按 stream_seq 升序取游标之后的事件。

        注意 payload **原样**返回：`list_events` 的瘦身（`_brief_value`）会把
        `text.delta` 的正文截成半句，同步通道不能复用。
        """
        sql = "SELECT * FROM session_events WHERE session_id = ? AND stream_seq > ?"
        params: list[Any] = [session_id, after]
        if types:
            placeholders = ",".join("?" for _ in types)
            sql += f" AND type IN ({placeholders})"
            params.extend(types)
        sql += " ORDER BY stream_seq ASC LIMIT ?"
        params.append(limit)
        return [_event_dict(row) for row in self._conn.execute(sql, params).fetchall()]

    def turn_context(self, session_id: str, turn_id: str) -> dict[str, Any] | None:
        """取该轮的 turn.context（seq=0），供同步通道还原 alias/message_id。"""
        row = self._conn.execute(
            "SELECT * FROM session_events"
            " WHERE session_id = ? AND turn_id = ? AND type = 'turn.context'"
            " ORDER BY stream_seq ASC LIMIT 1",
            (session_id, turn_id),
        ).fetchone()
        return None if row is None else _event_dict(row)["payload"]

    def latest_request_trace(self, session_id: str) -> dict[str, Any] | None:
        """最近一行请求留痕（`turn.context` 或 `request.bound`）。

        进程重启后用它播种「上一份 header 是哪一行」，否则每个会话重启后的第一个回合
        都要重写一次全量 header。只读一行，代价可以忽略。
        """
        row = self._conn.execute(
            "SELECT * FROM session_events"
            " WHERE session_id = ? AND type IN ('turn.context', 'request.bound')"
            " ORDER BY stream_seq DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return None if row is None else _event_dict(row)

    def message_after_seq(
        self, session_id: str, *, after_seq: int, limit: int = 200
    ) -> list[dict[str, Any]]:
        """取会话内 seq > after_seq 的消息（升序），供增量同步消息表。"""
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE session_id = ? AND seq > ?"
            " ORDER BY seq ASC, id ASC LIMIT ?",
            (session_id, after_seq, limit),
        ).fetchall()
        return [_message_dict(row) for row in rows]

    def last_message_id(self, session_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT id FROM messages WHERE session_id = ? ORDER BY seq DESC, id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return row["id"] if row is not None else None

    def turn_was_rewound(self, session_id: str, turn_id: str) -> bool:
        """这一轮是否已经被 `turn.rewound` 作废过（网络重试的幂等判据）。

        回溯请求成功后网络断了、客户端原样重放同一请求时，`turn_id` 已经不是
        最后一轮，但日志里留着它的回溯事件；这时应该 no-op 而不是 409。
        """
        for event in self.log.events(session_id):
            if event.get("type") != "turn.rewound":
                continue
            payload = event.get("payload")
            if isinstance(payload, dict) and payload.get("turn_id") == turn_id:
                return True
        return False

    def history_items(
        self, session_id: str, *, after_seq: int | None = None
    ) -> list[dict[str, Any]]:
        """会话历史条目，按序号升序；用于拼装下一次请求的 items。

        ``after_seq`` 是手动 compaction 的 cutoff：只取 cutoff 之后的新消息，
        之前的旧消息由 compacted_summary 代表。

        空助手消息不进历史：失败轮次会落一条 ``role=assistant`` 且正文为空的消息，
        而严格厂商（Moonshot/kimi）不接受「既没有正文、也没有 tool_calls」的
        助手消息，会直接 400（线上真实案例：会话里留了一条失败轮次的空消息，
        换到 kimi-k3 就再也发不出去）。这类消息不带任何信息，丢掉即可。
        工具调用条目（``item_type=function_call``）不受影响——它们的载荷在
        ``arguments`` 里，助手正文本来就是空的。
        """
        sql = "SELECT * FROM messages WHERE session_id = ?"
        params: list[Any] = [session_id]
        if after_seq is not None:
            sql += " AND seq > ?"
            params.append(after_seq)
        sql += " ORDER BY seq ASC, id ASC"
        rows = self._conn.execute(sql, params).fetchall()
        history: list[dict[str, Any]] = []
        for row in rows:
            entry = self._history_entry(row)
            if entry is not None:
                history.append(entry)
        return history

    def _history_entry(self, row: sqlite3.Row) -> dict[str, Any] | None:
        """一行 messages → 回放给模型的条目；不过滤的返回 None。

        `vendor.portico.seq` 是内部序号（出站前按 `portico.*` 剔除），压缩器
        靠它把 anchors / pins / cutoff 对齐到 messages.seq。
        """
        if _is_empty_assistant_message(row):
            return None
        item = Item(**_item_dict(row))
        # 账单这类「只给人看」的条目：留在界面与库里，但不回灌模型。
        if _is_ephemeral_model_item(item):
            return None
        # 折叠占位同样只给人看：回灌会被模型照抄（一条消息 100+ 次占位）。
        if _is_filler_collapsed_item(item):
            return None
        # 读侧兜底脱敏：历史里已有的凭据（代码修复之前落库的）也不再发给厂商。
        item = redact_item_secrets(item)
        vendor = dict(item.vendor or {})
        vendor["portico.seq"] = int(row["seq"])
        return item.model_copy(update={"vendor": vendor}).model_dump(mode="json")

    def turn_items(self, session_id: str, turn_id: str) -> list[dict[str, Any]]:
        """某一轮落库的消息条目（按 seq 升序；对账用）。"""
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE session_id = ? AND turn_id = ?"
            " ORDER BY seq ASC, id ASC",
            (session_id, turn_id),
        ).fetchall()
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

    def tool_output(self, session_id: str, call_id: str) -> dict[str, Any] | None:
        """按工具调用 id 取回原始结果正文（压缩句柄的还原入口）。

        压缩把结果正文换成句柄后，模型需要时可以用 `recall` 把原文取回来；
        原文一直在 `messages` 里（`function_call_output` 全量落库），这里只做
        一次按会话的 LIKE 预筛 + 精确比对，不做全表扫描。
        """
        rows = self._conn.execute(
            "SELECT id, seq, content_json, meta_json, created_at FROM messages "
            "WHERE session_id = ? AND item_type = 'function_call_output' "
            "AND meta_json LIKE ? ORDER BY seq DESC LIMIT 50",
            (session_id, f"%{call_id}%"),
        ).fetchall()
        for row in rows:
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if str(meta.get("call_id") or "") != call_id:
                continue
            try:
                content = json.loads(row["content_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                content = []
            text = "\n".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict) and part.get("type") in (None, "text")
            )
            return {
                "call_id": call_id,
                "text": text,
                "message_id": row["id"],
                "seq": int(row["seq"]),
                "created_at": row["created_at"],
            }
        return None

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

    def set_compaction(
        self,
        session_id: str,
        *,
        summary: str,
        through_seq: int,
        trigger: str = "manual",
    ) -> dict[str, Any] | None:
        """手动 /compact、/reset 的入口：推进 surface 并双写旧字段。

        reset 是硬边界：清空 facts/anchors/pins，material/evidence 都从 reset
        cutoff 起算，回滚链断开（parent_id=None）；旧 checkpoint 行留审计。
        """
        surface = self.context_surface(session_id)
        expected = int(surface["revision"]) if surface is not None else None
        previous_through = int(surface["material_through_seq"]) if surface is not None else 0
        previous_evidence = (
            int(surface["checkpoint"]["evidence_from_seq"]) if surface is not None else 0
        )
        if trigger == "reset":
            anchors = {"objective_seq": None, "last_user_seq": None}
            material_from = int(through_seq)
            evidence_from = int(through_seq)
            parent_id: str | None = None
            facts: list[dict[str, Any]] = []
        else:
            # 手动 /compact 只换叙事，保留已有 facts（结构化真源不能被摘要清空）。
            facts = list(surface["facts"]) if surface is not None else []
            anchors = self._legacy_anchors(session_id, int(through_seq))
            material_from = min(previous_through, int(through_seq))
            evidence_from = min(previous_evidence, material_from)
            parent_id = None  # 由 commit 沿用当前 checkpoint
        return self.commit_context_checkpoint(
            session_id,
            summary_md=summary,
            facts=facts,
            anchors=anchors,
            pins=[],
            material_from_seq=material_from,
            material_through_seq=int(through_seq),
            evidence_from_seq=evidence_from,
            evidence_through_seq=int(through_seq),
            trigger=trigger,
            expected_revision=expected,
            parent_id=parent_id,
            break_chain=trigger == "reset",
            legacy=trigger == "reset",
        )

    # ---------- 持久上下文视图（surface） ----------

    def _context_state_row(self, session_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM session_context_state WHERE session_id = ?", (session_id,)
        ).fetchone()

    def _checkpoint_row(self, checkpoint_id: str | None) -> sqlite3.Row | None:
        if not checkpoint_id:
            return None
        return self._conn.execute(
            "SELECT * FROM context_checkpoints WHERE id = ?", (checkpoint_id,)
        ).fetchone()

    @staticmethod
    def _json_value(text: str | None, default: Any) -> Any:
        if not text:
            return default
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return default
        return value if isinstance(value, type(default)) else default

    def _legacy_anchors(self, session_id: str, through_seq: int) -> dict[str, int | None]:
        """首条 / 最近一条用户消息的 seq（只看到 cutoff 为止）。"""
        rows = self._conn.execute(
            "SELECT seq, role, item_type, content_json FROM messages"
            " WHERE session_id = ? AND seq <= ? ORDER BY seq ASC",
            (session_id, int(through_seq)),
        ).fetchall()
        first: int | None = None
        last: int | None = None
        for row in rows:
            if row["item_type"] != "message" or row["role"] != "user":
                continue
            try:
                content = json.loads(row["content_json"] or "[]")
            except (TypeError, ValueError):
                content = []
            text = "".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ).strip()
            if not text:
                continue
            if first is None:
                first = int(row["seq"])
            last = int(row["seq"])
        return {"objective_seq": first, "last_user_seq": last}

    def context_surface(self, session_id: str) -> dict[str, Any] | None:
        """当前生效的 surface：state + active checkpoint + 解析后的 anchors/pins/facts。

        读优先级：新表有行就用新表；没有才回退旧字段（并在回退时就地回填一条
        legacy checkpoint）。不做 max——max 会在回滚/重置后把 stale cutoff 复活。
        """
        state = self._context_state_row(session_id)
        legacy = self.get_compaction(session_id)
        if state is None:
            if legacy is None:
                return None
            self._backfill_legacy_surface(session_id, legacy)
            state = self._context_state_row(session_id)
        elif legacy is not None and int(legacy["through_seq"]) > int(
            state["material_through_seq"]
        ):
            # 回滚到旧代码期间它推进过 old 字段：以旧字段为准补一条 legacy，
            # 重建 anchors，不在读路径做 max。
            self._backfill_legacy_surface(session_id, legacy)
            state = self._context_state_row(session_id)
        if state is None:
            return None
        checkpoint = self._checkpoint_row(state["checkpoint_id"])
        if checkpoint is None:
            return None
        facts = normalize_facts(self._json_value(checkpoint["facts_json"], []))
        anchors = self._json_value(state["anchors_json"], {})
        if not isinstance(anchors, dict):
            anchors = {}
        pins = self._json_value(state["pins_json"], [])
        if not isinstance(pins, list):
            pins = []
        return {
            "session_id": session_id,
            "revision": int(state["revision"]),
            "material_through_seq": int(state["material_through_seq"]),
            "evidence_through_seq": int(state["evidence_through_seq"]),
            "checkpoint_id": str(state["checkpoint_id"]),
            "anchors": anchors,
            "pins": pins,
            "facts": facts,
            "last_observed_tokens": state["last_observed_tokens"],
            "last_estimate_tokens": state["last_estimate_tokens"],
            "observed_at_seq": state["observed_at_seq"],
            "calibration": state["calibration"],
            "model": state["model"],
            "deployment": state["deployment"],
            "poisoned": bool(state["poisoned"]),
            "poisoned_at": state["poisoned_at"],
            "filler_degraded_streak": int(state["filler_degraded_streak"] or 0),
            "checkpoint": {
                "id": checkpoint["id"],
                "generation": int(checkpoint["generation"]),
                "parent_id": checkpoint["parent_id"],
                "status": checkpoint["status"],
                "legacy": bool(checkpoint["legacy"]),
                "material_from_seq": int(checkpoint["material_from_seq"]),
                "material_through_seq": int(checkpoint["material_through_seq"]),
                "evidence_from_seq": int(checkpoint["evidence_from_seq"]),
                "evidence_through_seq": int(checkpoint["evidence_through_seq"]),
                "summary_md": checkpoint["summary_md"] or "",
                "summary_chars": int(checkpoint["summary_chars"] or 0),
                "facts_chars": int(checkpoint["facts_chars"] or 0),
                "facts_format": int(checkpoint["facts_format"] or 1),
                "recount": bool(checkpoint["recount"]),
                "trigger": checkpoint["trigger"] or "",
                "created_at": checkpoint["created_at"],
            },
        }

    def _backfill_legacy_surface(
        self,
        session_id: str,
        legacy: dict[str, Any],
    ) -> None:
        """旧字段 → 一条 legacy=1 的 active checkpoint + 一行 state。"""
        through = int(legacy["through_seq"])
        summary = str(legacy.get("summary") or "")
        is_reset = summary.lstrip().startswith(RESET_SUMMARY_PREFIX)
        # reset 是硬边界：legacy 回填也不能把重置前的目标/最后指令当 anchors 捞回来。
        anchors = (
            {"objective_seq": None, "last_user_seq": None}
            if is_reset
            else self._legacy_anchors(session_id, through)
        )
        material_from = through if is_reset else 0
        evidence_from = through if is_reset else 0
        now = utcnow_iso()
        with self._conn:
            state = self._context_state_row(session_id)
            revision = int(state["revision"]) + 1 if state is not None else 1
            row = self._conn.execute(
                "SELECT COALESCE(MAX(generation), 0) AS generation FROM context_checkpoints"
                " WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            generation = int(row["generation"]) + 1
            checkpoint_id = new_id("ckpt")
            self._conn.execute(
                "INSERT INTO context_checkpoints"
                " (id, session_id, generation, parent_id, status, legacy,"
                "  material_from_seq, material_through_seq, evidence_from_seq, evidence_through_seq,"
                "  summary_md, facts_json, facts_format, anchors_json, pins_json,"
                "  summary_chars, facts_chars, trigger, created_at)"
                " VALUES (?, ?, ?, NULL, 'active', 1, ?, ?, ?, ?, ?, '[]', ?, ?, '[]', ?, 0, 'manual', ?)",
                (
                    checkpoint_id,
                    session_id,
                    generation,
                    material_from,
                    through,
                    evidence_from,
                    through,
                    summary,
                    FACTS_FORMAT_VERSION,
                    json.dumps(anchors, ensure_ascii=False),
                    len(summary),
                    now,
                ),
            )
            if state is None:
                self._conn.execute(
                    "INSERT INTO session_context_state"
                    " (session_id, revision, material_through_seq, evidence_through_seq,"
                    "  checkpoint_id, anchors_json, pins_json, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, '[]', ?)",
                    (
                        session_id,
                        revision,
                        through,
                        through,
                        checkpoint_id,
                        json.dumps(anchors, ensure_ascii=False),
                        now,
                    ),
                )
            else:
                self._conn.execute(
                    "UPDATE session_context_state SET revision = ?, material_through_seq = ?,"
                    " evidence_through_seq = ?, checkpoint_id = ?, anchors_json = ?,"
                    " pins_json = '[]', filler_degraded_streak = 0, filler_last_degraded_turn = NULL, poisoned = 0,"
                    " poisoned_at = NULL, updated_at = ? WHERE session_id = ?",
                    (
                        revision,
                        through,
                        through,
                        checkpoint_id,
                        json.dumps(anchors, ensure_ascii=False),
                        now,
                        session_id,
                    ),
                )
                self._conn.execute(
                    "UPDATE context_checkpoints SET status = 'superseded'"
                    " WHERE session_id = ? AND id != ?",
                    (session_id, checkpoint_id),
                )
            self._prune_checkpoints(session_id)

    def _prune_checkpoints(self, session_id: str, keep_superseded: int = 3) -> None:
        rows = self._conn.execute(
            "SELECT id FROM context_checkpoints WHERE session_id = ? AND status = 'superseded'"
            " ORDER BY generation DESC",
            (session_id,),
        ).fetchall()
        stale = [row["id"] for row in rows[keep_superseded:]]
        for checkpoint_id in stale:
            self._conn.execute(
                "DELETE FROM context_checkpoints WHERE id = ? AND status = 'superseded'",
                (checkpoint_id,),
            )

    def _paired_rows(self, session_id: str, rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
        """给 function_call / output 补上配对行，避免孤立工具结果。"""
        by_seq: dict[int, sqlite3.Row] = {int(row["seq"]): row for row in rows}
        for row in list(rows):
            item_type = row["item_type"]
            if item_type not in ("function_call", "function_call_output"):
                continue
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except (TypeError, ValueError):
                continue
            call_id = str(meta.get("call_id") or "")
            if not call_id:
                continue
            candidates = self._conn.execute(
                "SELECT * FROM messages WHERE session_id = ? AND item_type IN"
                " ('function_call', 'function_call_output') AND meta_json LIKE ?"
                " ORDER BY seq ASC LIMIT 50",
                (session_id, f'%{call_id}%'),
            ).fetchall()
            for candidate in candidates:
                try:
                    candidate_meta = json.loads(candidate["meta_json"] or "{}")
                except (TypeError, ValueError):
                    continue
                if str(candidate_meta.get("call_id") or "") != call_id:
                    continue
                by_seq.setdefault(int(candidate["seq"]), candidate)
        return [by_seq[seq] for seq in sorted(by_seq)]

    def context_message_items(
        self, session_id: str, seqs: Iterable[int], *, include_pairs: bool = False
    ) -> list[dict[str, Any]]:
        """按 seq 取回逐字条目（anchors / pins 重注入用）。

        与 `history_items` 共用过滤与脱敏；`include_pairs` 会把工具调用与结果
        一起补齐，只取结果会被厂商 400。
        """
        wanted = sorted({int(seq) for seq in seqs if int(seq) > 0})
        if not wanted:
            return []
        placeholders = ",".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"SELECT * FROM messages WHERE session_id = ? AND seq IN ({placeholders})"
            " ORDER BY seq ASC",
            (session_id, *wanted),
        ).fetchall()
        if include_pairs:
            rows = self._paired_rows(session_id, list(rows))
        entries: list[dict[str, Any]] = []
        for row in rows:
            entry = self._history_entry(row)
            if entry is not None:
                entries.append(entry)
        return entries

    def context_message_texts(
        self, session_id: str, seqs: Iterable[int]
    ) -> dict[int, str]:
        """按 seq 取回原文（evidence 的 quote/support 校验用）。"""
        wanted = sorted({int(seq) for seq in seqs if int(seq) > 0})
        if not wanted:
            return {}
        placeholders = ",".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"SELECT seq, content_json FROM messages WHERE session_id = ?"
            f" AND seq IN ({placeholders}) ORDER BY seq ASC",
            (session_id, *wanted),
        ).fetchall()
        texts: dict[int, str] = {}
        for row in rows:
            try:
                content = json.loads(row["content_json"] or "[]")
            except (TypeError, ValueError):
                content = []
            texts[int(row["seq"])] = "".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        return texts

    def context_range_items(
        self, session_id: str, from_seq: int, through_seq: int, *, limit: int = 4000
    ) -> list[dict[str, Any]]:
        """原文区间 `(from_seq, through_seq]` 的条目（全量重摘用）。

        与 history_items 共用过滤/脱敏；limit 只防一次性读爆内存，调用方按
        40k token 再分块。
        """
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE session_id = ? AND seq > ? AND seq <= ?"
            " ORDER BY seq ASC LIMIT ?",
            (session_id, int(from_seq), int(through_seq), int(limit)),
        ).fetchall()
        entries: list[dict[str, Any]] = []
        for row in rows:
            entry = self._history_entry(row)
            if entry is not None:
                entries.append(entry)
        return entries

    def context_recount_exists(
        self, session_id: str, *, material_from_seq: int, material_through_seq: int
    ) -> bool:
        """同一 material range 是否已经全量重摘过（≤1 次）。"""
        row = self._conn.execute(
            "SELECT 1 FROM context_checkpoints WHERE session_id = ? AND recount = 1"
            " AND material_from_seq = ? AND material_through_seq = ? LIMIT 1",
            (session_id, int(material_from_seq), int(material_through_seq)),
        ).fetchone()
        return row is not None

    def context_health(self, session_id: str) -> dict[str, Any]:
        """上下文健康（不要求已有 checkpoint）：poisoned / 连续退化轮数。"""
        state = self._context_state_row(session_id)
        if state is None:
            return {"poisoned": False, "poisoned_at": None, "filler_degraded_streak": 0}
        return {
            "poisoned": bool(state["poisoned"]),
            "poisoned_at": state["poisoned_at"],
            "filler_degraded_streak": int(state["filler_degraded_streak"] or 0),
        }

    def _turn_index(self, session_id: str) -> int:
        """当前是会话里的第几轮（按日志里的 turn/start 计数）。"""
        try:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM session_log_events WHERE session_id = ?"
                " AND type = 'turn/start'",
                (session_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            return 0
        return int(row[0] or 0) if row is not None else 0

    def record_context_degradation(
        self,
        session_id: str,
        *,
        degraded: bool,
        turn_index: int | None = None,
    ) -> dict[str, Any]:
        """记录一轮 filler/T4 退化：连续两轮退化即标 poisoned（只标记）。

        不自动 reset、不删历史；`poisoned` 只用于暂停 goal 自动续行与前端横幅。
        """
        now = utcnow_iso()
        with self.log.lease(session_id, owner=self.log.current_owner), self._conn:
            state = self._context_state_row(session_id)
            if state is None:
                self._conn.execute(
                    "INSERT INTO session_context_state"
                    " (session_id, revision, material_through_seq, evidence_through_seq,"
                    "  updated_at) VALUES (?, 0, 0, 0, ?)",
                    (session_id, now),
                )
                state = self._context_state_row(session_id)
            streak = int(state["filler_degraded_streak"] or 0)
            total = int(state["filler_degraded_total"] or 0)
            poisoned = bool(state["poisoned"])
            poisoned_at = state["poisoned_at"]
            last_turn = state["filler_last_degraded_turn"]
            current_turn = int(turn_index) if turn_index is not None else self._turn_index(session_id)
            if degraded:
                streak += 1
                total += 1
                within_window = (
                    last_turn is not None
                    and current_turn > 0
                    and 0 <= current_turn - int(last_turn) <= 10
                )
                if (streak >= 2 or within_window) and not poisoned:
                    poisoned = True
                    poisoned_at = now
                last_turn = current_turn or last_turn
            else:
                streak = 0
            self._conn.execute(
                "UPDATE session_context_state SET filler_degraded_streak = ?,"
                " filler_degraded_total = ?, poisoned = ?, poisoned_at = ?,"
                " filler_last_degraded_turn = ?, updated_at = ? WHERE session_id = ?",
                (streak, total, 1 if poisoned else 0, poisoned_at, last_turn, now, session_id),
            )
        return {
            "degraded": degraded,
            "streak": streak,
            "total": total,
            "poisoned": poisoned,
            "poisoned_at": poisoned_at,
        }

    def session_has_work_token(self, session_id: str) -> bool:
        """会话是否绑定了工作令牌（令牌发起的请求不允许 reset 上下文）。"""
        try:
            row = self._conn.execute(
                "SELECT 1 FROM work_token_bindings WHERE scope_type = 'session'"
                " AND scope_id = ? LIMIT 1",
                (session_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            return False
        return row is not None

    def record_context_observation(
        self,
        session_id: str,
        *,
        observed_tokens: int = 0,
        estimate_tokens: int | None = None,
        model: str | None = None,
        deployment: str | None = None,
    ) -> None:
        """记录 anchored 校准的锚点：上一轮真实 usage 与本轮请求估算。

        切模型/部署时重置 observed（旧前缀的真实值不能拿来锚定新模型）。
        没有 state 的会话（还没压缩过）直接忽略。
        """
        if self._context_state_row(session_id) is None:
            return
        now = utcnow_iso()
        with self.log.lease(session_id, owner=self.log.current_owner), self._conn:
            state = self._context_state_row(session_id)
            if state is None:
                return
            switched = bool(
                (model and state["model"] and model != state["model"])
                or (
                    deployment
                    and state["deployment"]
                    and deployment != state["deployment"]
                )
            )
            observed = int(observed_tokens or 0)
            if switched:
                self._conn.execute(
                    "UPDATE session_context_state SET last_observed_tokens = NULL,"
                    " observed_at_seq = NULL, calibration = NULL, calibration_samples = 0,"
                    " model = ?, deployment = ?, updated_at = ? WHERE session_id = ?",
                    (model, deployment, now, session_id),
                )
            if observed > 0:
                self._conn.execute(
                    "UPDATE session_context_state SET last_observed_tokens = ?,"
                    " observed_at_seq = material_through_seq,"
                    " calibration_samples = calibration_samples + 1, updated_at = ?"
                    " WHERE session_id = ?",
                    (observed, now, session_id),
                )
            if estimate_tokens is not None and int(estimate_tokens) > 0:
                self._conn.execute(
                    "UPDATE session_context_state SET last_estimate_tokens = ?,"
                    " updated_at = ? WHERE session_id = ?",
                    (int(estimate_tokens), now, session_id),
                )
            if model and not state["model"]:
                self._conn.execute(
                    "UPDATE session_context_state SET model = ?, deployment = ?,"
                    " updated_at = ? WHERE session_id = ?",
                    (model, deployment, now, session_id),
                )

    def commit_context_checkpoint(
        self,
        session_id: str,
        *,
        summary_md: str,
        facts: Sequence[dict[str, Any]] | None = None,
        anchors: dict[str, Any] | None = None,
        pins: list[dict[str, Any]] | None = None,
        material_from_seq: int,
        material_through_seq: int,
        evidence_from_seq: int,
        evidence_through_seq: int,
        trigger: str,
        model: str | None = None,
        deployment: str | None = None,
        usage: dict[str, Any] | None = None,
        tokens_before: int | None = None,
        tokens_after: int | None = None,
        window: int | None = None,
        window_source: str | None = None,
        legacy: bool = False,
        recount: bool = False,
        expected_revision: int | None = None,
        parent_id: str | None = None,
        break_chain: bool = False,
        keep_versions: int = 3,
    ) -> dict[str, Any] | None:
        """单事务提交：insert active + CAS state + supersede parent + 双写旧字段。

        CAS 冲突返回 None（本次请求继续用旧 surface，下一次触发重试）。
        """
        normalized = normalize_facts(facts or [])
        anchors_json = json.dumps(anchors or {}, ensure_ascii=False)
        pins_json = json.dumps(pins or [], ensure_ascii=False)
        now = utcnow_iso()
        checkpoint_id = new_id("ckpt")
        try:
            with self.log.lease(session_id, owner=self.log.current_owner), self._conn:
                state = self._context_state_row(session_id)
                revision = int(state["revision"]) if state is not None else 0
                if expected_revision is not None and expected_revision != revision:
                    raise _SurfaceConflict
                row = self._conn.execute(
                    "SELECT COALESCE(MAX(generation), 0) AS generation FROM context_checkpoints"
                    " WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                generation = int(row["generation"]) + 1
                parent = parent_id
                if not break_chain and parent is None and state is not None:
                    parent = state["checkpoint_id"]
                self._conn.execute(
                    "INSERT INTO context_checkpoints"
                    " (id, session_id, generation, parent_id, status, legacy,"
                    "  material_from_seq, material_through_seq, evidence_from_seq, evidence_through_seq,"
                    "  summary_md, facts_json, facts_format, anchors_json, pins_json,"
                    "  summary_chars, facts_chars, trigger, model, deployment, usage_json,"
                    "  tokens_before, tokens_after, window, window_source, recount, created_at)"
                    " VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        checkpoint_id,
                        session_id,
                        generation,
                        parent,
                        1 if legacy else 0,
                        int(material_from_seq),
                        int(material_through_seq),
                        int(evidence_from_seq),
                        int(evidence_through_seq),
                        summary_md,
                        json.dumps(normalized, ensure_ascii=False),
                        FACTS_FORMAT_VERSION,
                        anchors_json,
                        pins_json,
                        len(summary_md),
                        facts_chars(normalized),
                        trigger,
                        model,
                        deployment,
                        json.dumps(usage, ensure_ascii=False) if usage else None,
                        tokens_before,
                        tokens_after,
                        window,
                        window_source,
                        1 if recount else 0,
                        now,
                    ),
                )
                if state is None:
                    changed = self._conn.execute(
                        "INSERT INTO session_context_state"
                        " (session_id, revision, material_through_seq, evidence_through_seq,"
                        "  checkpoint_id, anchors_json, pins_json, updated_at)"
                        " VALUES (?, 1, ?, ?, ?, ?, ?, ?)",
                        (
                            session_id,
                            int(material_through_seq),
                            int(evidence_through_seq),
                            checkpoint_id,
                            anchors_json,
                            pins_json,
                            now,
                        ),
                    ).rowcount
                else:
                    cleared_poison = (
                        ", filler_degraded_streak = 0, filler_last_degraded_turn = NULL, poisoned = 0, poisoned_at = NULL"
                        if break_chain
                        else ""
                    )
                    changed = self._conn.execute(
                        "UPDATE session_context_state SET revision = revision + 1,"
                        " material_through_seq = ?, evidence_through_seq = ?, checkpoint_id = ?,"
                        " anchors_json = ?, pins_json = ?, updated_at = ?"
                        + cleared_poison +
                        " WHERE session_id = ? AND revision = ?",
                        (
                            int(material_through_seq),
                            int(evidence_through_seq),
                            checkpoint_id,
                            anchors_json,
                            pins_json,
                            now,
                            session_id,
                            revision,
                        ),
                    ).rowcount
                if not changed:
                    raise _SurfaceConflict
                self._conn.execute(
                    "UPDATE context_checkpoints SET status = 'superseded'"
                    " WHERE session_id = ? AND id != ?",
                    (session_id, checkpoint_id),
                )
                # 过渡期双写：旧代码只读旧字段，回滚后仍看到当前 cutoff。
                self._conn.execute(
                    "UPDATE sessions SET compacted_through_seq = ?, compacted_summary = ?,"
                    " updated_at = ? WHERE id = ?",
                    (int(material_through_seq), summary_md, now, session_id),
                )
                self._prune_checkpoints(session_id, keep_versions)
        except (_SurfaceConflict, sqlite3.IntegrityError):
            return None
        return {
            "checkpoint_id": checkpoint_id,
            "generation": generation,
            "revision": revision + 1,
            "material_through_seq": int(material_through_seq),
            "evidence_through_seq": int(evidence_through_seq),
            "facts_count": len(normalized),
            "facts_chars": facts_chars(normalized),
            "summary_chars": len(summary_md),
        }

    # ---------- 质量门缓存 ----------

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

    _USAGE_TOKEN_KEYS = ("input_tokens", "output_tokens", "reasoning_tokens", "cached_tokens")

    def usage_by_turn(self, session_id: str) -> list[dict[str, Any]]:
        """按 turn 聚合用量（M4-c）。

        数据源是**轨迹事件**，不是消息上的 `usage_json`：

        * `step.end` 每一圈一条，带着这一圈的 usage；
        * `turn.end` 一条，带着这一轮各圈累加后的合计（`pipeline._merge_usage`）。

        以前只扫「带 usage_json 的消息」，于是没有正文消息的轮次会整体消失：一轮
        在 `ask_user` 上挂起（`finish_reason=tool_calls`）时，最后落库的是几只
        `function_call` 条目，它们不带 usage，这一轮在用量页上就少了一行——而对话
        界面照样数它（线上真实案例：「费用计算」会话 4 轮只显示 3 轮）。

        两个口子必须分开算，别混：

        * `input_tokens` 是**这一轮所有上游调用之和**——工具循环里每次调用都会
          把整段历史重新发上去，所以 172 圈的轮次加起来可以轻松超过窗口好几倍。
          这是账单口径，用于「每 turn 用量」与费用。
        * `context_input_tokens` 只取**最后一次上游调用**的 prompt token，那才是
          这一刻真实压在上下文窗口里的量。界面上的「最近一轮上下文 N%」必须用
          它，用求和值会算出 300%、1200% 这种假数字（线上真实案例）。
        """
        # 回溯作废的轮次事件还在日志里（供审计），但已经不是会话的一部分。
        rewound: set[str] = set()
        for row in self._conn.execute(
            "SELECT payload_json FROM session_events"
            " WHERE session_id = ? AND type = 'turn.rewound'",
            (session_id,),
        ).fetchall():
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and payload.get("turn_id"):
                rewound.add(str(payload["turn_id"]))

        # 界面上的轮次是**按消息**数出来的（`list_turns` 与前端同一口径）。有的
        # 轮次只有轨迹、一条消息都没落（上游卡死、进程半路挂掉），对话里根本
        # 看不到它；用量页若把它算进去，就会多出一行谁也认不出的「Turn N」。
        # 反过来，两边都必须有：轮数以这份消息口径为准，顺序也按它排。
        message_turns: dict[str, dict[str, Any]] = {
            str(row["turn_id"]): {
                "seq": int(row["first_seq"]),
                "created_at": str(row["created_at"] or ""),
            }
            for row in self._conn.execute(
                "SELECT turn_id, MIN(seq) AS first_seq, MIN(created_at) AS created_at"
                " FROM messages WHERE session_id = ? AND turn_id IS NOT NULL"
                "   AND turn_id != '' AND turn_id != ?"
                " GROUP BY turn_id",
                (session_id, STATE_TURN),
            ).fetchall()
        }

        turns: dict[str, dict[str, Any]] = {}
        summed: dict[str, dict[str, Any]] = {}
        closed: set[str] = set()
        event_turns: set[str] = set()

        def bucket(turn_id: str, created_at: str) -> dict[str, Any]:
            entry = turns.get(turn_id)
            if entry is None:
                entry = {
                    "turn_id": turn_id,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                    "cached_tokens": 0,
                    # 最后一次上游调用的 prompt token（真实上下文占用）；算不出来时留空。
                    "context_input_tokens": None,
                    # 没配价目表时保持空：界面显示「—」，不能假装花了 0 元。
                    "cost_usd": None,
                    # 这一轮里没配价的调用数（>0 表示费用不完整）
                    "unpriced_requests": 0,
                    "steps": 0,
                    "created_at": created_at,
                }
                turns[turn_id] = entry
            return entry

        for row in self._conn.execute(
            "SELECT turn_id, type, payload_json, created_at FROM session_events"
            " WHERE session_id = ? AND type IN ('step.end', 'turn.end')"
            " ORDER BY created_at ASC, seq ASC",
            (session_id,),
        ).fetchall():
            turn_id = str(row["turn_id"] or "")
            if not turn_id or turn_id == STATE_TURN or turn_id in rewound:
                continue
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                continue
            usage = payload.get("usage") if isinstance(payload, dict) else None
            if not isinstance(usage, dict):
                usage = {}
            entry = bucket(turn_id, row["created_at"])
            event_turns.add(turn_id)
            if row["type"] == "turn.end":
                # 轮末合计是权威值：各圈相加的结果，且带着 meter 算好的费用。
                # 上下文占用不跟着改：它是「最后一次调用」，由 step.end 覆盖写入。
                closed.add(turn_id)
                for key in self._USAGE_TOKEN_KEYS:
                    entry[key] = int(usage.get(key) or 0)
                if entry["context_input_tokens"] is None:
                    entry["context_input_tokens"] = int(usage.get("input_tokens") or 0) or None
                self._apply_usage_cost(entry, usage)
                continue
            # step.end：先按圈累加，作为没有 turn.end（老数据/进程半路挂掉）时的兜底。
            entry["steps"] = int(entry["steps"]) + 1
            total = summed.setdefault(
                turn_id,
                {"tokens": dict.fromkeys(self._USAGE_TOKEN_KEYS, 0), "cost_usd": None,
                 "unpriced_requests": 0},
            )
            for key in self._USAGE_TOKEN_KEYS:
                total["tokens"][key] += int(usage.get(key) or 0)
            if usage.get("cost_usd") is None:
                total["unpriced_requests"] += 1
            else:
                total["cost_usd"] = float(total["cost_usd"] or 0.0) + float(usage["cost_usd"])
            # 上下文占用取最后一次上游调用的 prompt token：按时间升序覆盖，
            # 最后留下的就是「这一刻压进窗口的量」。
            value = int(usage.get("input_tokens") or 0)
            if value > 0:
                entry["context_input_tokens"] = value

        for turn_id, total in summed.items():
            entry = turns[turn_id]
            step_tokens = sum(int(total["tokens"][key]) for key in self._USAGE_TOKEN_KEYS)
            if turn_id in closed and sum(
                int(entry[key]) for key in self._USAGE_TOKEN_KEYS
            ) > 0:
                # 有轮末合计且确实记到了量：以它为准（同一份数据，不重复相加）。
                # 逐圈没价目但轮末合计有价（meter 在 turn.end 才结账）时不算残缺，
                # 只有整轮都没价才把「有几圈没算钱」带出来。
                if entry["cost_usd"] is None and int(total["unpriced_requests"]) > 0:
                    entry["unpriced_requests"] = int(total["unpriced_requests"])
                continue
            # 轮末合计缺失（进程半路挂掉）或全零（失败轮没等到 usage）：退回按圈累加。
            if step_tokens <= 0:
                continue
            for key in self._USAGE_TOKEN_KEYS:
                entry[key] = int(total["tokens"][key])
            entry["cost_usd"] = total["cost_usd"]
            entry["unpriced_requests"] = total["unpriced_requests"]
        # 没有任何轨迹事件的轮次（老会话、或只落了消息的历史数据）：退回消息上的
        # usage_json。只在**这一轮完全没有事件**时用，避免和事件相加算成双份。
        for row in self._conn.execute(
            "SELECT turn_id, usage_json, created_at FROM messages"
            " WHERE session_id = ? AND usage_json IS NOT NULL AND turn_id IS NOT NULL"
            "   AND turn_id != '' AND turn_id != ? ORDER BY seq ASC",
            (session_id, STATE_TURN),
        ).fetchall():
            turn_id = str(row["turn_id"])
            if turn_id in event_turns or turn_id in rewound:
                continue
            try:
                usage = json.loads(row["usage_json"] or "{}")
            except json.JSONDecodeError:
                usage = {}
            entry = bucket(turn_id, row["created_at"])
            for key in self._USAGE_TOKEN_KEYS:
                entry[key] += int(usage.get(key) or 0)
            self._apply_usage_cost(entry, usage)

        # 消息里有、轨迹里一行都没有的轮次（生成还没跑起来进程就没了、老数据）：
        # 补一行全零，让用量页的「Turn N」与对话里的「第 N 轮」始终一一对应。
        # 没有数据不等于没有这一轮；缺行会让用户以为少了一轮。
        for turn_id, meta in message_turns.items():
            bucket(turn_id, meta["created_at"])

        for entry in turns.values():
            # 兜底：只有一次上游调用（或轨迹丢了）时，合计值就等于上下文占用。
            # 多轮且没有 step 数据的会话算不出真实占用——留空，界面据此不显示
            # 百分比，而不是拿求和值编一个 300%。
            if entry["context_input_tokens"] is None and int(entry["steps"]) <= 1:
                entry["context_input_tokens"] = int(entry["input_tokens"]) or None
        # 轮次顺序直接跟对话一致（`list_turns` 按首条消息的 seq 排）。以前按
        # 事件 created_at 排，轨迹与消息的落库时刻会差几毫秒，长会话里偶发错位。
        ordered = sorted(
            (entry for entry in turns.values() if entry["turn_id"] in message_turns),
            key=lambda item: message_turns[item["turn_id"]]["seq"],
        )
        return ordered

    @staticmethod
    def _apply_usage_cost(entry: dict[str, Any], usage: dict[str, Any]) -> None:
        """把一次 usage 的费用并进桶：没价目的单独计数，别当成免费。"""
        cost = usage.get("cost_usd")
        if cost is None:
            entry["unpriced_requests"] = int(entry.get("unpriced_requests") or 0) + 1
        else:
            entry["cost_usd"] = float(entry["cost_usd"] or 0.0) + float(cost)

    # ---------- 事件流 ----------

    def append_event(
        self,
        *,
        session_id: str,
        turn_id: str,
        seq: int | None,
        type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """追加一条事件。事件流只追加，不改写。

        `stream_seq` 在同一个事务里取号（`MAX + 1`）：单写者前提下足够，唯一索引
        兜住异常并发。`seq` 传 `None` 表示状态事件（不属于任何一轮生成），此时用
        负的 `stream_seq` 当轮内序号。写完调一次通知钩子，订阅者从库里读增量。
        """
        ident = new_id("evt")
        now = utcnow_iso()
        with self._conn:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(stream_seq), 0) + 1 FROM session_events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            stream_seq = int(row[0])
            if seq is None:
                seq = -stream_seq
            try:
                self._conn.execute(
                    "INSERT INTO session_events"
                    " (id, session_id, turn_id, seq, stream_seq, type, payload_json, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        ident,
                        session_id,
                        turn_id,
                        seq,
                        stream_seq,
                        type,
                        json.dumps(payload, ensure_ascii=False, default=str),
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                # 典型原因：复用同一个 turn_id 从 seq 1 重新生成（rpcId 重放 /
                # 显式 generation_id）。给一条能直接定位的错，而不是裸 IntegrityError。
                raise SessionLogError(
                    f"事件序号冲突（session={session_id} turn={turn_id} seq={seq}）："
                    "同一轮不能用重复的 seq 重新生成；重放请分配新的 generation_id。"
                ) from exc
        self._notify(session_id)
        return {
            "id": ident,
            "session_id": session_id,
            "turn_id": turn_id,
            "seq": seq,
            "stream_seq": stream_seq,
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

    def turn_start_stream_seq(self, session_id: str, turn_id: str) -> int | None:
        """该轮在同步流里的起点（最小的 stream_seq）；没有事件时返回 None。

        前端恢复连接时要从这一轮的**开头**重放，而不是从当前游标往后——
        中间掉线期间的帧不会再补发，只能按轮重放。
        """
        row = self._conn.execute(
            "SELECT MIN(stream_seq) FROM session_events WHERE session_id = ? AND turn_id = ?",
            (session_id, turn_id),
        ).fetchone()
        value = row[0] if row is not None else None
        return int(value) if value is not None else None

    def turn_max_seq(self, session_id: str, turn_id: str) -> int:
        """该轮已有事件的最大 seq（没有则 0）；对账补行时接在它后面。"""
        row = self._conn.execute(
            "SELECT MAX(seq) FROM session_events WHERE session_id = ? AND turn_id = ?",
            (session_id, turn_id),
        ).fetchone()
        value = row[0] if row is not None else None
        return int(value) if value is not None else 0

    def unfinished_turns(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """有 `turn.context` 但没有 `turn.end` 的轮次：进程重启留下的半轮。

        轨迹事件是轮末批量落库的，进程半路挂掉时通常连 `turn.start` 都没有，
        只有逐条落库的 `turn.context`/增量事件，所以对账锚点选 `turn.context`。
        """
        rows = self._conn.execute(
            "SELECT c.session_id AS session_id, c.turn_id AS turn_id,"
            " MAX(c.created_at) AS created_at"
            " FROM session_events c"
            " WHERE c.type = 'turn.context'"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM session_events e"
            "       WHERE e.session_id = c.session_id AND e.turn_id = c.turn_id"
            "         AND e.type = 'turn.end'"
            "   )"
            " GROUP BY c.session_id, c.turn_id"
            " ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "session_id": row["session_id"],
                "turn_id": row["turn_id"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def turn_has_assistant(self, session_id: str, turn_id: str) -> bool:
        """这一轮是否已经有助手消息（只认 message，不认工具调用/结果条目）。"""
        row = self._conn.execute(
            "SELECT 1 FROM messages WHERE session_id = ? AND turn_id = ?"
            " AND role = 'assistant' AND item_type = 'message' LIMIT 1",
            (session_id, turn_id),
        ).fetchone()
        return row is not None

    def turn_ids(self, session_id: str) -> list[str]:
        """会话里出现过的生成轮次，按时间升序。"""
        rows = self._conn.execute(
            "SELECT DISTINCT turn_id FROM session_events WHERE session_id = ?"
            " ORDER BY MIN(created_at) ASC, turn_id ASC",
            (session_id,),
        ).fetchall()
        return [row["turn_id"] for row in rows]

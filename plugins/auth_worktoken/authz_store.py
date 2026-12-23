"""工作令牌的 SQLite 存储：令牌、绑定、会话设置、审计。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def new_token_id() -> str:
    return f"wt_{uuid.uuid4().hex[:20]}"


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class WorkTokenStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # ---------- 令牌 ----------

    def create(
        self,
        *,
        name: str,
        description: str,
        grants: dict[str, Any],
        enabled: bool = False,
        expires_at: str | None = None,
        created_by: str = "local",
    ) -> dict[str, Any]:
        token_id = new_token_id()
        now = utcnow_iso()
        with self._conn:
            self._conn.execute(
                "INSERT INTO work_tokens"
                " (id, name, description, grants_json, enabled, expires_at, created_at,"
                "  updated_at, created_by, version)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                (
                    token_id,
                    name,
                    description,
                    json.dumps(grants, ensure_ascii=False, sort_keys=True),
                    1 if enabled else 0,
                    expires_at,
                    now,
                    now,
                    created_by,
                ),
            )
        return self.get(token_id)  # type: ignore[return-value]

    def get(self, token_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM work_tokens WHERE id = ?", (token_id,)
        ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["grants"] = json.loads(item.pop("grants_json") or "{}")
        item["enabled"] = bool(item["enabled"])
        return item

    def list(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM work_tokens ORDER BY created_at DESC, id DESC"
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["grants"] = json.loads(item.pop("grants_json") or "{}")
            item["enabled"] = bool(item["enabled"])
            out.append(item)
        return out

    def update(
        self,
        token_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        grants: dict[str, Any] | None = None,
        enabled: bool | None = None,
        expires_at: str | None = None,
        set_expires: bool = False,
        expected_version: int | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        current = self.get(token_id)
        if current is None:
            return None, "not_found"
        if expected_version is not None and int(current["version"]) != expected_version:
            return current, "version_conflict"
        fields: list[str] = []
        params: list[Any] = []
        if name is not None:
            fields.append("name = ?")
            params.append(name)
        if description is not None:
            fields.append("description = ?")
            params.append(description)
        if grants is not None:
            fields.append("grants_json = ?")
            params.append(json.dumps(grants, ensure_ascii=False, sort_keys=True))
        if enabled is not None:
            fields.append("enabled = ?")
            params.append(1 if enabled else 0)
        if set_expires:
            fields.append("expires_at = ?")
            params.append(expires_at)
        if fields:
            fields.extend(["updated_at = ?", "version = version + 1"])
            params.extend([utcnow_iso(), token_id])
            with self._conn:
                self._conn.execute(
                    f"UPDATE work_tokens SET {', '.join(fields)} WHERE id = ?", params
                )
        return self.get(token_id), None

    def set_enabled(self, token_id: str, enabled: bool) -> dict[str, Any] | None:
        with self._conn:
            self._conn.execute(
                "UPDATE work_tokens SET enabled = ?, updated_at = ?, version = version + 1"
                " WHERE id = ?",
                (1 if enabled else 0, utcnow_iso(), token_id),
            )
        return self.get(token_id)

    def delete(self, token_id: str) -> bool:
        with self._conn:
            cur = self._conn.execute("DELETE FROM work_tokens WHERE id = ?", (token_id,))
        return cur.rowcount > 0

    # ---------- 凭证登记 ----------

    def list_credentials(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM work_credentials ORDER BY name"
        ).fetchall()
        return [dict(row) for row in rows]

    def get_credential(self, name: str) -> dict[str, Any] | None:
        return _row(
            self._conn.execute(
                "SELECT * FROM work_credentials WHERE name = ?", (name,)
            ).fetchone()
        )

    def upsert_credential(
        self,
        *,
        name: str,
        platform: str,
        kind: str,
        label: str = "",
        created_by: str = "local",
    ) -> dict[str, Any]:
        now = utcnow_iso()
        with self._conn:
            self._conn.execute(
                "INSERT INTO work_credentials"
                " (name, platform, kind, label, created_by, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(name) DO UPDATE SET platform = excluded.platform,"
                "  kind = excluded.kind, label = excluded.label, updated_at = excluded.updated_at",
                (name, platform, kind, label, created_by, now, now),
            )
        return self.get_credential(name)  # type: ignore[return-value]

    def delete_credential(self, name: str) -> bool:
        with self._conn:
            cur = self._conn.execute(
                "DELETE FROM work_credentials WHERE name = ?", (name,)
            )
        return cur.rowcount > 0

    def record_verify(self, name: str, *, ok: bool, detail: str) -> None:
        now = utcnow_iso()
        with self._conn:
            self._conn.execute(
                "UPDATE work_credentials SET last_verified_at = ?, last_verify_ok = ?,"
                " last_verify_detail = ?, updated_at = ? WHERE name = ?",
                (now, 1 if ok else 0, detail[:500], now, name),
            )

    def credential_names(self) -> set[str]:
        rows = self._conn.execute("SELECT name FROM work_credentials").fetchall()
        return {str(row["name"]) for row in rows}

    def tokens_referencing_secret(self, name: str) -> list[str]:
        """哪些令牌引用了这把凭证（repos[].credential_secret 或 secrets[]）。"""
        out: list[str] = []
        for token in self.list():
            grants = token.get("grants") or {}
            names: set[str] = set()
            for repo in grants.get("repos") or []:
                if isinstance(repo, dict) and repo.get("credential_secret"):
                    names.add(str(repo["credential_secret"]))
            for item in grants.get("secrets") or []:
                names.add(str(item))
            if name in names:
                out.append(str(token["name"]))
        return out

    # ---------- 绑定 ----------

    def binding_ids(self, scope_type: str, scope_id: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT token_id FROM work_token_bindings"
            " WHERE scope_type = ? AND scope_id = ? ORDER BY created_at, token_id",
            (scope_type, scope_id),
        ).fetchall()
        return [str(row["token_id"]) for row in rows]

    def bindings_for_token(self, token_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM work_token_bindings WHERE token_id = ?", (token_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    def set_bindings(
        self, scope_type: str, scope_id: str, token_ids: Iterable[str], *, created_by: str = "local"
    ) -> list[str]:
        wanted = list(dict.fromkeys(token_ids))
        now = utcnow_iso()
        with self._conn:
            self._conn.execute(
                "DELETE FROM work_token_bindings WHERE scope_type = ? AND scope_id = ?",
                (scope_type, scope_id),
            )
            for token_id in wanted:
                self._conn.execute(
                    "INSERT OR IGNORE INTO work_token_bindings"
                    " (token_id, scope_type, scope_id, created_at, created_by)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (token_id, scope_type, scope_id, now, created_by),
                )
        return self.binding_ids(scope_type, scope_id)

    def purge_scope(self, scope_type: str, scope_id: str) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM work_token_bindings WHERE scope_type = ? AND scope_id = ?",
                (scope_type, scope_id),
            )
            if scope_type == "session":
                self._conn.execute(
                    "DELETE FROM work_token_session_settings WHERE session_id = ?", (scope_id,)
                )

    def purge_dangling(self, *, session_ids: set[str], project_ids: set[str]) -> int:
        """启动对账：删掉指向已不存在的会话/项目的绑定。"""
        removed = 0
        with self._conn:
            for scope_type, ids in (("session", session_ids), ("project", project_ids)):
                rows = self._conn.execute(
                    "SELECT scope_id FROM work_token_bindings WHERE scope_type = ?",
                    (scope_type,),
                ).fetchall()
                for row in rows:
                    scope_id = str(row["scope_id"])
                    if scope_id not in ids:
                        cur = self._conn.execute(
                            "DELETE FROM work_token_bindings WHERE scope_type = ? AND scope_id = ?",
                            (scope_type, scope_id),
                        )
                        removed += cur.rowcount
        return removed

    # ---------- 会话设置 ----------

    def inherit_project(self, session_id: str) -> bool:
        row = self._conn.execute(
            "SELECT inherit_project FROM work_token_session_settings WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return True if row is None else bool(row["inherit_project"])

    def set_inherit_project(self, session_id: str, inherit: bool) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO work_token_session_settings (session_id, inherit_project, updated_at)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT(session_id) DO UPDATE SET inherit_project = excluded.inherit_project,"
                " updated_at = excluded.updated_at",
                (session_id, 1 if inherit else 0, utcnow_iso()),
            )

    # ---------- 会话/项目解析 ----------

    def session_info(self, session_id: str) -> dict[str, Any] | None:
        """沿 `/` 回溯派生会话，返回根会话的 id/project_id/workspace。"""
        candidate = str(session_id or "")
        while candidate:
            row = self._conn.execute(
                "SELECT id, project_id, workspace FROM sessions WHERE id = ?", (candidate,)
            ).fetchone()
            if row is not None:
                return dict(row)
            if "/" not in candidate:
                return None
            candidate = candidate.rsplit("/", 1)[0]
        return None

    def project_info(self, project_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT id, workspace FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def all_session_ids(self) -> set[str]:
        rows = self._conn.execute("SELECT id FROM sessions").fetchall()
        return {str(row["id"]) for row in rows}

    def all_project_ids(self) -> set[str]:
        rows = self._conn.execute("SELECT id FROM projects").fetchall()
        return {str(row["id"]) for row in rows}

    # ---------- 审计 ----------

    def audit(
        self,
        *,
        session_id: str,
        root_session_id: str,
        resource_type: str,
        resource: str,
        action: str,
        decision: str,
        reason: str = "",
        rule: str = "",
        token_ids: Iterable[str] = (),
        request_id: str = "",
        call_id: str = "",
    ) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO authz_audit"
                " (at, session_id, root_session_id, request_id, call_id, resource_type,"
                "  resource, action, decision, reason, rule, token_ids_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    utcnow_iso(),
                    session_id,
                    root_session_id,
                    request_id,
                    call_id,
                    resource_type,
                    resource,
                    action,
                    decision,
                    reason,
                    rule,
                    json.dumps(list(token_ids), ensure_ascii=False),
                ),
            )

    def list_audit(
        self,
        *,
        session_id: str | None = None,
        decision: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM authz_audit"
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if decision:
            clauses.append("decision = ?")
            params.append(decision)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        rows = self._conn.execute(sql, params).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["token_ids"] = json.loads(item.pop("token_ids_json") or "[]")
            out.append(item)
        return out

    def prune_audit(self, *, keep_days: int) -> int:
        if keep_days <= 0:
            return 0
        cutoff = (datetime.now(UTC) - timedelta(days=keep_days)).isoformat()
        with self._conn:
            cur = self._conn.execute("DELETE FROM authz_audit WHERE at < ?", (cutoff,))
        return cur.rowcount


__all__ = ["WorkTokenStore", "new_token_id", "utcnow_iso"]

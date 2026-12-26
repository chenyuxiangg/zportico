"""默认令牌迁移：发布工具拆分后自动补进 default，并移除已删除的 ship。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from portico.kernel.storage import migrate

MIGRATIONS = (
    Path(__file__).resolve().parents[3] / "plugins" / "auth_worktoken" / "migrations"
)


def _seed_token(conn: sqlite3.Connection, name: str, allow: list[str]) -> str:
    grants = {"tools": {"allow": allow, "deny": []}, "fs": []}
    conn.execute(
        "INSERT INTO work_tokens (id, name, grants_json, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (f"wt_{name}", name, json.dumps(grants), "2026-01-01T00:00:00+00:00", "old"),
    )
    return json.dumps(grants)


def _allow(conn: sqlite3.Connection, token_id: str) -> list[str]:
    raw = conn.execute(
        "SELECT grants_json FROM work_tokens WHERE id = ?", (token_id,)
    ).fetchone()[0]
    return list(json.loads(raw)["tools"]["allow"])


def test_default_token_gets_split_release_tools() -> None:
    conn = sqlite3.connect(":memory:")
    for name in ("001_work_tokens.sql", "002_work_credentials.sql"):
        conn.executescript((MIGRATIONS / name).read_text(encoding="utf-8"))
    _seed_token(conn, "default", ["read", "git_push", "ship"])
    _seed_token(conn, "other", ["read", "ship"])

    applied = migrate(conn, "auth.worktoken", MIGRATIONS)
    assert "003_default_release_tools" in applied

    allow = _allow(conn, "wt_default")
    assert allow[:2] == ["read", "git_push"]
    assert "ship" not in allow
    for name in ("git_merge", "git_push_main", "git_tag"):
        assert allow.count(name) == 1
    assert _allow(conn, "wt_other") == ["read", "ship"]

    # 迁移只跑一次：再次调用不会重复追加。
    assert migrate(conn, "auth.worktoken", MIGRATIONS) == []
    assert _allow(conn, "wt_default") == allow

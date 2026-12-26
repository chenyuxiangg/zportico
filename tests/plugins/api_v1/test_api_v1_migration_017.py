"""迁移 017 的升级路径：已经在跑的库升上来之后会话不丢、不重复归档。

真实场景：线上库里已有会话（016 的表结构），017 只做 `ALTER TABLE ... ADD COLUMN`
再加两张索引。最要紧的三件事：

1. 老会话读出来 `folder_id` / `archived_at` 都是 NULL —— 也就是「活跃」，不会被
   误当成归档会话而从列表里消失；
2. 索引建得出来（017 里的 `CREATE INDEX` 引用的是刚加的列）；
3. 升级只发生一次，重复启动不重放（`ALTER TABLE` 重放会报错，插件就起不来）。

照 015 的做法：**先真的跑到 016**，不手搓近似 schema。
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

from portico.kernel.storage import migrate

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = REPO_ROOT / "plugins" / "api_v1" / "migrations"
MIGRATION_017 = "017_session_folders"


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _indexes(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA index_list({table})") if row[1] is not None}


def _legacy_db(tmp_path: Path) -> sqlite3.Connection:
    """升到 016（017 之前的状态）。"""
    legacy_dir = tmp_path / "migrations-016"
    legacy_dir.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.stem == MIGRATION_017:
            continue
        shutil.copy(path, legacy_dir / path.name)
    conn = sqlite3.connect(tmp_path / "db.sqlite")
    conn.row_factory = sqlite3.Row
    applied = migrate(conn, "api.v1", legacy_dir)
    assert applied, "016 及之前的迁移必须能从一个空库跑起来"
    assert "folder_id" not in _columns(conn, "sessions")
    return conn


def test_upgrade_adds_archive_columns_and_keeps_sessions(tmp_path: Path) -> None:
    conn = _legacy_db(tmp_path)
    conn.execute(
        "INSERT INTO sessions (id, title, model, created_at, updated_at)"
        " VALUES ('sess_old', '老对话', 'fake', '2026-03-01T00:00:00+00:00',"
        " '2026-03-02T00:00:00+00:00')"
    )
    conn.commit()

    applied = migrate(conn, "api.v1", MIGRATIONS)

    assert applied == [MIGRATION_017]
    assert {"folder_id", "archived_at"} <= set(_columns(conn, "sessions"))
    # 老会话默认是活跃的：不会因为升级突然从列表里消失
    row = conn.execute(
        "SELECT title, folder_id, archived_at FROM sessions WHERE id = 'sess_old'"
    ).fetchone()
    assert (row["title"], row["folder_id"], row["archived_at"]) == ("老对话", None, None)
    # 排序与归档过滤要走的索引确实建出来了
    assert {"idx_sessions_updated", "idx_sessions_archived"} <= _indexes(conn, "sessions")
    assert "idx_session_folders_scope" in _indexes(conn, "session_folders")


def test_upgrade_is_not_reapplied(tmp_path: Path) -> None:
    """第二次 migrate 不该重放 017（ALTER 重放会抛错，等于插件起不来）。"""
    conn = _legacy_db(tmp_path)
    assert migrate(conn, "api.v1", MIGRATIONS) == [MIGRATION_017]
    assert migrate(conn, "api.v1", MIGRATIONS) == []

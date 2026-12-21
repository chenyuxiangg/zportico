"""迁移 015 的升级路径：014 的老库升上来之后必须照常工作。

真实场景是线上已经在跑的库：`projects` 表是 006 建的、里面已经有项目行。
015 只做 `ALTER TABLE ... ADD COLUMN`，所以最要紧的是三件事——

1. 老行读出来是「空覆盖」（NULL → `{}`），不是崩、也不是凭空多出限制；
2. 升级只在第一次发生，重复启动不该重放（ALTER 重复会报错，插件就起不来）；
3. 老库里的项目仍然能按会话解析出「全继承全局」。

这里不手搓一张 `projects` 表，而是**先真的跑到 014**——手写的近似 schema 会和
后面的迁移对不上（曾经因为少一列直接 SQL 报错），那测的就不是升级路径了。
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

from portico.kernel.storage import migrate

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = REPO_ROOT / "plugins" / "api_v1" / "migrations"
MIGRATION_015 = "015_project_agent"
# 插件目录是扁平导入的（部署时也是这样），测试里手动加进去才 import 得到。
if str(REPO_ROOT / "plugins" / "api_v1") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "plugins" / "api_v1"))


def _legacy_db(tmp_path: Path) -> sqlite3.Connection:
    """把库升到 014（015 之前的状态）：拷一份迁移目录、去掉 015 再跑。"""
    legacy_dir = tmp_path / "migrations-014"
    legacy_dir.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.stem == MIGRATION_015:
            continue
        shutil.copy(path, legacy_dir / path.name)
    conn = sqlite3.connect(tmp_path / "db.sqlite")
    conn.row_factory = sqlite3.Row
    applied = migrate(conn, "api.v1", legacy_dir)
    assert applied, "014 及之前的迁移必须能从一个空库跑起来"
    assert "agent_json" not in _columns(conn, "projects")
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _insert_project(conn: sqlite3.Connection, project_id: str = "proj_old") -> None:
    conn.execute(
        "INSERT INTO projects (id, name, workspace, repo_url, created_at, updated_at)"
        " VALUES (?, '老项目', '/workspaces/old', 'git@example.com:o/r.git', 'n', 'n')",
        (project_id,),
    )
    conn.commit()


def test_upgrade_adds_agent_column_and_keeps_rows(tmp_path: Path) -> None:
    conn = _legacy_db(tmp_path)
    _insert_project(conn)

    applied = migrate(conn, "api.v1", MIGRATIONS)

    assert applied == [MIGRATION_015]
    assert "agent_json" in _columns(conn, "projects")
    # 老行还在，覆盖是 NULL——读侧要把它当「完全继承全局」。
    row = conn.execute("SELECT name, agent_json FROM projects WHERE id = 'proj_old'").fetchone()
    assert (row["name"], row["agent_json"]) == ("老项目", None)
    conn.close()


def test_upgrade_is_idempotent_across_restarts(tmp_path: Path) -> None:
    conn = _legacy_db(tmp_path)
    _insert_project(conn)

    first = migrate(conn, "api.v1", MIGRATIONS)
    second = migrate(conn, "api.v1", MIGRATIONS)

    assert first == [MIGRATION_015]
    assert second == [], "已经应用过的迁移不该再跑一遍"
    conn.close()


def test_store_reads_legacy_rows_as_empty_overrides(tmp_path: Path) -> None:
    """老库升上来之后，store 必须把 NULL 读成 `{}`（= 完全继承全局）。"""
    from portico_api_v1_store import SessionStore

    conn = _legacy_db(tmp_path)
    _insert_project(conn)
    migrate(conn, "api.v1", MIGRATIONS)

    store = SessionStore(conn)
    project = store.get_project("proj_old")
    assert project is not None
    assert project["agent"] == {}
    assert store.project_agent("proj_old") == {}
    conn.close()

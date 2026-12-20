"""迁移器的健壮性：目录里混进非 SQL 文件时不能把插件拖挂。

macOS 上打包/拷贝会带出 AppleDouble 影子文件（`._001_init.sql`），它们是二进制，
按 UTF-8 读会抛解码错误 —— 插件直接启动失败，整条工具链跟着塌。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from portico.kernel.storage import migrate


def _migration_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "migrations"
    directory.mkdir()
    (directory / "001_init.sql").write_text(
        "CREATE TABLE IF NOT EXISTS todos (id TEXT PRIMARY KEY);\n", encoding="utf-8"
    )
    return directory


def test_migrate_applies_sql_files(tmp_path: Path) -> None:
    directory = _migration_dir(tmp_path)
    conn = sqlite3.connect(tmp_path / "db.sqlite")
    applied = migrate(conn, "demo", directory)
    assert applied == ["001_init"]
    conn.close()


def test_migrate_skips_appledouble_shadow_files(tmp_path: Path) -> None:
    """`._001_init.sql` 是二进制影子文件：跳过它，不能抛解码错误。"""
    directory = _migration_dir(tmp_path)
    (directory / "._001_init.sql").write_bytes(b"\x00\x05\x16\x07" + b"\xa3" * 60)
    conn = sqlite3.connect(tmp_path / "db.sqlite")
    applied = migrate(conn, "demo", directory)
    assert applied == ["001_init"]
    conn.close()


def test_migrate_skips_hidden_sql_files(tmp_path: Path) -> None:
    directory = _migration_dir(tmp_path)
    (directory / ".002_hidden.sql").write_text("SELECT 1;\n", encoding="utf-8")
    conn = sqlite3.connect(tmp_path / "db.sqlite")
    applied = migrate(conn, "demo", directory)
    assert applied == ["001_init"]
    conn.close()

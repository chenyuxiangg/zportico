"""存储引导：连接工厂与迁移执行。

插件通过 `ctx.storage` 拿到 SQLite 连接工厂与目录；迁移脚本由各插件自带
（`migrations/*.sql`），按文件名顺序幂等执行。
"""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _split_sql(script: str) -> list[str]:
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        statements.append(buffer.strip())
    return [s for s in statements if s and not all(not ln.strip() or ln.strip().startswith("--") for ln in s.splitlines())]


def migrate(conn: sqlite3.Connection, plugin_id: str, migrations_dir: Path) -> list[str]:
    """应用未执行过的迁移，返回本次应用的版本列表。"""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS _portico_migrations ("
        " plugin_id TEXT NOT NULL, version TEXT NOT NULL, applied_at TEXT NOT NULL,"
        " PRIMARY KEY (plugin_id, version))"
    )
    applied = {row[0] for row in conn.execute("SELECT version FROM _portico_migrations WHERE plugin_id = ?", (plugin_id,))}
    done: list[str] = []
    for path in sorted(migrations_dir.glob("*.sql")):
        # 跳过隐藏文件与 macOS 的 AppleDouble 影子文件（`._001_init.sql`）：
        # 它们不是 SQL，按 UTF-8 读会直接抛解码错误，把整个插件拖挂。
        if path.name.startswith(".") or path.name.startswith("._"):
            continue
        version = path.stem
        if version in applied:
            continue
        statements = _split_sql(path.read_text(encoding="utf-8"))
        with conn:
            for statement in statements:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO _portico_migrations (plugin_id, version, applied_at) VALUES (?, ?, ?)",
                (plugin_id, version, datetime.now(UTC).isoformat()),
            )
        done.append(version)
    return done


class StorageFactory:
    def __init__(self, config: Any) -> None:
        self._config = config
        self.base: Path = config.storage_dir

    def ensure_dirs(self) -> None:
        for path in (self.base, self.vectors_dir(), self.files_dir()):
            path.mkdir(parents=True, exist_ok=True)

    def sqlite_path(self, name: str | None = None) -> Path:
        return self.base / (name or self._config.storage.sqlite)

    def sqlite(self, *, name: str | None = None, readonly: bool = False) -> sqlite3.Connection:
        target = name or self._config.storage.sqlite
        if target == ":memory:":
            conn = sqlite3.connect(":memory:")
        else:
            path = self.sqlite_path(target)
            path.parent.mkdir(parents=True, exist_ok=True)
            if readonly:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            else:
                conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def vectors_dir(self) -> Path:
        return self.base / self._config.storage.vectors

    def duckdb_path(self) -> Path:
        return self.base / self._config.storage.duckdb

    def files_dir(self) -> Path:
        return self.base / self._config.storage.files

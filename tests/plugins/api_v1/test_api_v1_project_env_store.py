"""项目共享环境：sessions.env_json 的迁移与读写。"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

from portico.kernel.storage import migrate

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "api_v1"
sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_store import SessionStore  # noqa: E402


@pytest.fixture()
def store(tmp_path: Path) -> SessionStore:
    connection = sqlite3.connect(tmp_path / "api_v1.db")
    connection.row_factory = sqlite3.Row
    migrate(connection, "api.v1", PLUGIN_DIR / "migrations")
    return SessionStore(connection)


def test_env_json_roundtrip(store: SessionStore) -> None:
    session = store.create_session(title="t")
    assert store.session_env(session["id"]) is None
    payload = {"enabled": True, "root": "/tmp/env", "pending": ["python:deps"]}
    store.set_session_env(session["id"], payload)
    assert store.session_env(session["id"]) == payload
    store.set_session_env(session["id"], None)
    assert store.session_env(session["id"]) is None


def test_env_json_column_exists(store: SessionStore) -> None:
    columns = [row[1] for row in store._conn.execute("PRAGMA table_info(sessions)")]  # noqa: SLF001
    assert "env_json" in columns

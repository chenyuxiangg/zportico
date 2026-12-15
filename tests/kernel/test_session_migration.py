"""旧库迁移：逐 token 事件 → 无损 assistant.stream。"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from portico.kernel.session_migration import compact_database
from portico.kernel.storage import migrate
from portico.kernel.stream_compact import expand_stream_records

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_store import SessionStore  # noqa: E402


def make_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    migrate(conn, "api.v1", PLUGIN_DIR / "migrations")
    store = SessionStore(conn)
    session = store.create_session(title="迁移")
    session_id = str(session["id"])
    turn_id = f"{session_id}:req_old"
    store.add_message(
        session_id=session_id,
        role="user",
        content=[{"type": "text", "text": "旧数据"}],
        turn_id=turn_id,
    )
    store.append_event(
        session_id=session_id,
        turn_id=turn_id,
        seq=0,
        type="turn.context",
        payload={"session_id": session_id, "turn_id": turn_id},
    )
    for seq, kind, text, extra in (
        (1, "text.delta", "你", {}),
        (2, "reasoning.delta", "想", {}),
        (3, "tool_call.delta", '{"command":', {"call_id": "c1", "name": "bash"}),
        (4, "text.delta", "好", {}),
        (5, "tool_call.delta", '"ls"}', {"call_id": "c1", "name": "bash"}),
    ):
        store.append_event(
            session_id=session_id,
            turn_id=turn_id,
            seq=seq,
            type=kind,
            payload={"type": kind, "seq": seq, "index": 0, "text": text, **extra},
        )
    conn.close()


def test_compact_database_is_lossless_and_idempotent(tmp_path: Path):
    db = tmp_path / "api_v1.db"
    make_db(db)

    stats = compact_database(db, vacuum=False, backup=False)
    assert stats["turns"] == 1
    assert stats["inserted"] == 1
    assert stats["deleted"] == 5

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT type, payload_json FROM session_events WHERE type = 'assistant.stream'"
    ).fetchall()
    assert len(rows) == 1
    payload = __import__("json").loads(rows[0]["payload_json"])
    chunks = expand_stream_records(payload["records"])
    assert "".join(c["text"] for c in chunks if c["type"] == "text.delta") == "你好"
    assert "".join(c["text"] for c in chunks if c["type"] == "reasoning.delta") == "想"
    assert "".join(c["text"] for c in chunks if c["type"] == "tool_call.delta") == '{"command":"ls"}'
    left = conn.execute(
        "SELECT COUNT(*) FROM session_events WHERE type IN"
        " ('text.delta','reasoning.delta','tool_call.delta')"
    ).fetchone()[0]
    assert left == 0
    conn.close()

    # 再跑一次不会重复插入。
    again = compact_database(db, vacuum=False, backup=False)
    assert again["turns"] == 0
    assert again["inserted"] == 0


def test_dry_run_does_not_write(tmp_path: Path):
    db = tmp_path / "api_v1.db"
    make_db(db)
    stats = compact_database(db, dry_run=True)
    assert stats["turns"] == 1

    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM session_events WHERE type = 'assistant.stream'").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM session_events WHERE type = 'text.delta'"
    ).fetchone()[0] == 2
    conn.close()

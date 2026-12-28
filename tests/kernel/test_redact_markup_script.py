"""存量清洗脚本：只改命中标记的正文，其余不动，并且先备份。"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_script():
    path = ROOT / "scripts" / "redact_tool_markup.py"
    spec = importlib.util.spec_from_file_location("redact_tool_markup_script", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE messages (id TEXT, session_id TEXT, content_json TEXT, meta_json TEXT)")
        conn.execute(
            "INSERT INTO messages VALUES (?,?,?,?)",
            (
                "m1",
                "s1",
                json.dumps(
                    [
                        {
                            "type": "text",
                            "text": "这两处都需要修正：</｜｜DSML｜｜ parameter>\n</｜｜DSML｜｜ calls>",
                        }
                    ],
                    ensure_ascii=False,
                ),
                "{}",
            ),
        )
        conn.execute(
            "INSERT INTO messages VALUES (?,?,?,?)",
            (
                "m2",
                "s1",
                json.dumps([{"type": "text", "text": "正常回答"}]),
                "{}",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_redacts_only_marked_messages_and_backs_up(tmp_path: Path):
    module = _load_script()
    db = tmp_path / "api_v1.db"
    _make_db(db)

    # dry-run 不改文件
    assert module.main(["--db", str(db)]) == 0
    rows = sqlite3.connect(db).execute("SELECT content_json FROM messages ORDER BY id").fetchall()
    assert "DSML" in rows[0][0]

    assert module.main(["--db", str(db), "--apply"]) == 0

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT content_json, meta_json FROM messages ORDER BY id").fetchall()
    finally:
        conn.close()
    assert "DSML" not in rows[0][0]
    assert "已丢弃" in rows[0][0]
    assert json.loads(rows[0][1])["markup_redacted"] is True
    # 没命中的消息一个字都不动
    assert rows[1][0] == json.dumps([{"type": "text", "text": "正常回答"}])
    assert json.loads(rows[1][1]) == {}
    # 备份留着
    assert list(tmp_path.glob("api_v1.db.bak-*"))

"""存量清洗脚本：标记与凭据都洗，未命中行一个字不动，并且先备份。"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

MARKUP = "这两处都需要修正：</｜｜DSML｜｜ parameter>\n</｜｜DSML｜｜ calls>"
#: 线上 sess_af504f650fd04a21：厂商解析完 DSML 块后留在正文里的裸闭合标签。
RESIDUE = "这些常量来自头文件，因此需要补齐 include 目录：</parameter>"
#: 模型照抄我们自己插入的「已丢弃」占位的形态（线上 2026-12-30 20:54 之后）。
PLACEHOLDER = "先确认：［工具调用标记已丢弃：模型把调用写成了文本，本段未执行］ 继续。"
SECRET = "PORTICO_GIT_TOKEN=github_pat_11AFU53TA0q0tFxVr315RR_Rw6TxS0jmgtHPHgOkN"


def _load_script():
    path = ROOT / "scripts" / "scrub_session_context.py"
    spec = importlib.util.spec_from_file_location("scrub_session_context_script", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _row(text: str) -> str:
    return json.dumps([{"type": "text", "text": text}], ensure_ascii=False)


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE messages (id TEXT, session_id TEXT, content_json TEXT, meta_json TEXT)"
        )
        conn.executemany(
            "INSERT INTO messages VALUES (?,?,?,?)",
            [
                ("m1", "s1", _row(MARKUP), "{}"),
                ("m2", "s1", _row(f"$ cat .env\n{SECRET}\n"), "{}"),
                ("m3", "s1", _row("正常回答"), "{}"),
                ("m4", "s1", _row(RESIDUE), "{}"),
                ("m5", "s1", _row(PLACEHOLDER), "{}"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def test_scrubs_markup_and_secrets_and_backs_up(tmp_path: Path):
    module = _load_script()
    db = tmp_path / "api_v1.db"
    _make_db(db)

    # dry-run 不改文件
    assert module.main(["--db", str(db)]) == 0
    rows = sqlite3.connect(db).execute("SELECT content_json FROM messages ORDER BY id").fetchall()
    assert "DSML" in rows[0][0] and "github_pat_" in rows[1][0]
    assert "</parameter>" in rows[3][0]

    assert module.main(["--db", str(db), "--apply"]) == 0

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT content_json, meta_json FROM messages ORDER BY id").fetchall()
    finally:
        conn.close()

    # 静默清洗：标记删掉、也不写「已丢弃」占位（模型会照抄那句话）
    assert "DSML" not in rows[0][0] and "已丢弃" not in rows[0][0]
    assert "这两处都需要修正" in rows[0][0]
    assert json.loads(rows[0][1])["markup_redacted"] is True
    assert "github_pat_" not in rows[1][0] and "PORTICO_GIT_TOKEN=***" in rows[1][0]
    assert json.loads(rows[1][1])["secrets_redacted"] is True
    # 裸闭合标签残片：只剥尾巴、正文保留
    assert "</parameter>" not in rows[3][0] and "include 目录：" in rows[3][0]
    assert json.loads(rows[3][1])["markup_redacted"] is True
    # 占位（模型照抄出来的）整句删掉、正文保留
    assert "已丢弃" not in rows[4][0] and "先确认：" in rows[4][0]
    assert json.loads(rows[4][1])["markup_redacted"] is True
    # 没命中的消息一个字都不动
    assert rows[2][0] == _row("正常回答")
    assert json.loads(rows[2][1]) == {}
    # 备份留着
    assert list(tmp_path.glob("api_v1.db.bak-*"))

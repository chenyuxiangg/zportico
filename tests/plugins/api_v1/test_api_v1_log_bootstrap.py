"""启动期派生投影对齐：老库升级路径（阶段 5）。

老库只有 `messages` 行、没有会话日志也没有派生版本戳。插件 `setup()` 里的
`_bootstrap_derived()` 必须把存量行补成日志事件，再建派生投影——
不跑迁移脚本直接升级也必须能用，且日志与投影指向同一份数据。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.storage import migrate

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_log import DERIVE_VERSION  # noqa: E402
from portico_api_v1_store import SessionStore  # noqa: E402


def _old_database(data_dir: Path) -> str:
    """造一个「老版本」库：只有 messages 行，没有日志、没有版本戳。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir / "api_v1.db")
    conn.row_factory = sqlite3.Row
    migrate(conn, "api.v1", PLUGIN_DIR / "migrations")
    store = SessionStore(conn)
    session = store.create_session(title="老库会话")
    session_id = str(session["id"])
    store.add_message(
        session_id=session_id,
        role="user",
        content=[{"type": "text", "text": "升级前的消息"}],
        turn_id="t_old",
    )
    store.add_message(
        session_id=session_id,
        role="assistant",
        content=[{"type": "text", "text": "升级前的回答"}],
        usage={"total_tokens": 9},
        turn_id="t_old",
    )
    # 抹掉阶段 5 才有的东西，模拟老库
    with conn:
        conn.execute("DELETE FROM session_log_events")
        conn.execute("DELETE FROM derived_state")
    conn.close()
    return session_id


@pytest.mark.asyncio
async def test_startup_backfills_log_for_old_database(make_harness):
    """启动后：存量 messages 已转成日志事件，派生版本戳已写入。"""
    harness = make_harness()
    session_id = _old_database(harness.kernel.config.storage_dir)
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        plugin = harness.kernel.plugins.get("api.v1").instance

        # 日志已回填：老库那两条消息各有一条事件
        events = plugin.store.log.events(session_id)
        assert [e["type"] for e in events] == ["user/message", "assistant/message"]

        # 派生版本戳已写入且与当前派生器一致
        assert plugin.store.log.derived_version(session_id) == DERIVE_VERSION

        # 派生投影内容正确（历史没丢）
        messages = plugin.store.history_items(session_id)
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert messages[1]["content"][0]["text"] == "升级前的回答"

        # 通过 HTTP 读也是同两条
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            body = (await http.get(f"/api/v1/sessions/{session_id}/messages")).json()
        assert len(body["items"]) == 2
        assert body["items"][0]["content"][0]["text"] == "升级前的消息"
    await harness.stop()


@pytest.mark.asyncio
async def test_startup_rebuilds_when_derived_version_stale(make_harness, tmp_path: Path):
    """派生版本不符时启动即重建（判据 12 的启动路径）。"""
    harness = make_harness()
    session_id = _old_database(harness.kernel.config.storage_dir)
    conn = sqlite3.connect(harness.kernel.config.storage_dir / "api_v1.db")
    conn.row_factory = sqlite3.Row
    store = SessionStore(conn)
    # 本用例只测「版本不符要重建」，所以先把日志补回来（老库回填由上一个用例
    # 覆盖），让日志与 messages 一致；之后把版本戳改成过期值。
    from portico_api_v1_log import SessionLog

    log = SessionLog(conn)
    rows = conn.execute(
        "SELECT id, session_id, parent_id, role, content_json, usage_json, status,"
        " created_at, item_type, meta_json, seq, turn_id FROM messages"
        " WHERE session_id = ? ORDER BY seq, id",
        (session_id,),
    ).fetchall()
    with conn:
        for row in rows:
            conn.execute(
                "INSERT INTO session_log_events"
                " (id, session_id, log_seq, turn_id, type, payload_json, rpc_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
                (
                    f"log_seed_{row['id']}",
                    session_id,
                    log.next_seq(session_id),
                    row["turn_id"] or "state",
                    "user/message" if row["role"] == "user" else "assistant/message",
                    json.dumps(
                        {
                            "item_id": row["id"],
                            "role": row["role"],
                            "content": json.loads(row["content_json"] or "[]"),
                            "meta": json.loads(row["meta_json"] or "{}"),
                            "parent_id": row["parent_id"],
                            "usage": json.loads(row["usage_json"])
                            if row["usage_json"]
                            else None,
                            "status": row["status"],
                            "created_at": row["created_at"],
                        }
                    ),
                    row["created_at"],
                ),
            )
    store.log.mark_derived(
        session_id=session_id, name="messages", version="0-stale", row_count=0
    )
    conn.commit()
    conn.close()

    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        plugin = harness.kernel.plugins.get("api.v1").instance
        # 启动后版本戳被刷新成当前版本（说明走了重建）
        assert plugin.store.log.derived_version(session_id) == DERIVE_VERSION
        messages = plugin.store.history_items(session_id)
        assert [m["role"] for m in messages] == ["user", "assistant"]
    await harness.stop()

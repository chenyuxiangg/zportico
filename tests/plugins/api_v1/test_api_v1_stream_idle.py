"""回归：同步流「尾部只剩被过滤掉的事件」时必须挂起等待，不能空转。

线上症状（ali_hy，0.1.131）：某个会话最后几行是 `turn.end` / `step.end`，
它们不在 `SYNC_DEFAULT_TYPES` 里；长连接 `/stream` 把积压推完之后
`events_after(types=wanted)` 永远返回空，但用来判断「是不是还有积压」的
`latest_stream_seq()` 不带 types 过滤，于是恒大于 cursor → `continue` 立刻重来。
一个空闲连接就能把一核跑满（实测服务启动 13 小时，CPU 时间 777 分钟）。

判据：追上积压后 0.4 秒内对 `events_after` 的调用次数应当是常数级，
而不是每轮一次地刷爆数据库。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}]


@pytest.fixture
async def stream_env(make_harness):
    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        record = await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, record.instance
    await harness.stop()


async def test_stream_waits_instead_of_spinning_when_tail_is_filtered(stream_env):
    http, plugin = stream_env
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    # 前提：这一轮的尾部确实有「默认过滤集合之外」的事件，否则本用例测不到空转。
    default_types = set(sys.modules[type(plugin).__module__].SYNC_DEFAULT_TYPES)
    rows = plugin.store.events_after(session["id"], after=0, limit=5000)
    assert rows, "这一轮没落任何事件，用例前提不成立"
    assert rows[-1]["type"] not in default_types, f"尾部事件 {rows[-1]['type']} 在默认过滤集合里"

    calls = {"n": 0}
    original = plugin.store.events_after

    def counting_events_after(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    plugin.store.events_after = counting_events_after
    try:
        # 不带 once：追上积压后应当挂在 waiter 上，而不是继续查库。
        task = asyncio.create_task(
            http.get(f"/api/v1/sessions/{session['id']}/stream", params={"after": 0})
        )
        await asyncio.sleep(0.4)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    finally:
        plugin.store.events_after = original

    assert calls["n"] <= 6, f"0.4 秒里查了 {calls['n']} 次库：同步流又在忙等"


async def test_latest_stream_seq_honours_types_filter(stream_env):
    """`latest_stream_seq(types=...)` 应当只数这些类型，与 events_after 同一口径。"""
    http, plugin = stream_env
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    default_types = list(sys.modules[type(plugin).__module__].SYNC_DEFAULT_TYPES)
    rows = plugin.store.events_after(session["id"], after=0, limit=5000)
    wanted = [row for row in rows if row["type"] in set(default_types)]
    assert wanted, "这一轮没落任何默认类型的事件，用例前提不成立"

    assert plugin.store.latest_stream_seq(session["id"], types=default_types) == wanted[-1][
        "stream_seq"
    ]
    assert plugin.store.latest_stream_seq(session["id"]) == rows[-1]["stream_seq"]
    assert plugin.store.latest_stream_seq(session["id"]) > wanted[-1]["stream_seq"]

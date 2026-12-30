"""退化正文留痕：折叠后的原文尾部落一条 `turn.filler` 状态事件。

正文在入库前就被折成占位了，如果只靠内核事件（进程内、不落库），复盘时
「模型当时到底写了什么」就再也查不到。这里锁两件事：事件落库、字段够用。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"


@pytest.fixture
async def client(make_harness):
    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def test_filler_event_is_persisted_for_postmortem(client):
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    plugin = harness.kernel.plugins.get("api.v1").instance
    plugin._pending["req_f1"] = {"session_id": session["id"], "turn_id": "sess:req_f1"}

    plugin._on_turn_filler(
        "turn.filler",
        {
            "request_id": "req_f1",
            "round": 351,
            "reason": "动作复读：7/9 行是 ≤8 字的碎片（占 78%）",
            "chars": 211,
            "tail": "现在调用。\n\n执行。\n\n调用：",
        },
    )

    events = (
        await http.get(f"/api/v1/sessions/{session['id']}/events?types=turn.filler")
    ).json()["items"]
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["round"] == 351
    assert "动作复读" in payload["reason"]
    assert payload["chars"] == 211
    assert "现在调用" in payload["tail"]


async def test_filler_event_without_pending_turn_is_ignored(client):
    """不在轮内（没有 pending）就不落库：没有 session 可挂。"""
    http, harness = client
    plugin = harness.kernel.plugins.get("api.v1").instance
    plugin._on_turn_filler("turn.filler", {"request_id": "req_missing"})
    # 不抛错即可；这条事件没有任何会话可归属。

"""契约测试：中途压缩要在事件流里留痕。

`turn.context` 每轮只写一次，所以同一轮里第二次以后的压缩以前查不到
（线上排查时看到的「一次都没压过」其实是记录丢了）。现在每次压缩都会
补一条 `context.compacted` 状态事件：不带 `dropped` 明细（明细在
turn.context / 请求留痕里），只留足以判断「压了没、压到多少」的字段。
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


async def test_midturn_compaction_is_persisted_as_state_event(client):
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    plugin = harness.kernel.plugins.get("api.v1").instance
    # 压缩事件在轮内到达：pending 里已经有这一轮时才会记（不在轮内就没人可挂）。
    plugin._pending["req_c1"] = {"session_id": session["id"], "turn_id": "sess:req_c1"}

    plugin._on_context_compacted(
        "context.compacted",
        {
            "request_id": "req_c1",
            "conversation_id": session["id"],
            "trigger": "pressure",
            "dropped_count": 1204,
            "kept_items": 500,
            "estimated_tokens_before": 293052,
            "estimated_tokens_after": 89837,
            "context_window": 131072,
            "context_window_source": "caps.compaction",
            "summarized": True,
            "summary_chars": 14346,
            "dropped": [{"action": "drop", "index": 0}] * 1204,
        },
    )

    events = (
        await http.get(f"/api/v1/sessions/{session['id']}/events?types=context.compacted")
    ).json()["items"]
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["request_id"] == "req_c1"
    assert payload["dropped_count"] == 1204
    assert payload["estimated_tokens_before"] == 293052
    assert payload["context_window_source"] == "caps.compaction"
    # 明细留在 turn.context 里，状态事件只留够判断的字段：别把事件流撑大。
    assert "dropped" not in payload

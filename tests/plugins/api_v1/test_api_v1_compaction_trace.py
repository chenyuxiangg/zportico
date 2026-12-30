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
            "layers": {"pins": 2, "handles": 1, "dedup": 0, "summarized": True},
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
    # 分层留痕要进 turn.context 的压缩记录（状态事件里不带，控制体积）。
    record = plugin._pending["req_c1"]["compactions"][0]
    assert record["layers"] == {"pins": 2, "handles": 1, "dedup": 0, "summarized": True}


async def test_compaction_transaction_events_are_persisted(client):
    """start/end 成对落进事件流：没配对的 start 就是「压到一半崩了」。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    plugin = harness.kernel.plugins.get("api.v1").instance
    plugin._pending["req_c2"] = {"session_id": session["id"], "turn_id": "sess:req_c2"}

    plugin._on_context_compaction_phase(
        "context.compaction.start",
        {
            "request_id": "req_c2",
            "conversation_id": session["id"],
            "trigger": "pressure",
            "previous": False,
            "trace_id": "trace_c2",
        },
    )
    plugin._on_context_compaction_phase(
        "context.compaction.end",
        {
            "request_id": "req_c2",
            "conversation_id": session["id"],
            "trigger": "pressure",
            "status": "ok",
            "compacted": True,
            "duration_ms": 42,
            "dropped_count": 7,
            "kept_items": 90,
            "estimated_tokens_before": 1000,
            "estimated_tokens_after": 600,
            "context_window": 131072,
            "trace_id": "trace_c2",
        },
    )

    events = (
        await http.get(f"/api/v1/sessions/{session['id']}/events")
    ).json()["items"]
    phases = [
        (event["type"], event["payload"])
        for event in events
        if event["type"].startswith("context.compaction.")
    ]
    assert [kind for kind, _ in phases] == [
        "context.compaction.start",
        "context.compaction.end",
    ]
    assert phases[0][1]["trigger"] == "pressure"
    assert phases[0][1]["previous"] is False
    assert phases[1][1]["status"] == "ok"
    assert phases[1][1]["dropped_count"] == 7
    assert phases[1][1]["estimated_tokens_after"] == 600
    # 只落白名单字段：事件流同时是同步通道，别把 trace 之类的东西带进去。
    assert "trace_id" not in phases[0][1]


async def test_skipped_compaction_writes_no_events(client):
    """没压成的「检查」不留事件：342 个回合都发 start/end，全落库会把事件流撑爆。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    plugin = harness.kernel.plugins.get("api.v1").instance
    plugin._pending["req_c3"] = {"session_id": session["id"], "turn_id": "sess:req_c3"}

    # 三个回合都只是「检查过、没压」
    for _ in range(3):
        plugin._on_context_compaction_phase(
            "context.compaction.start",
            {"request_id": "req_c3", "conversation_id": session["id"], "trigger": "pressure"},
        )
        plugin._on_context_compaction_phase(
            "context.compaction.end",
            {"request_id": "req_c3", "trigger": "pressure", "status": "skipped", "compacted": False},
        )
    # 只有 start、没有 end（模拟崩在压缩中间）：缓冲里的东西同样不落库
    plugin._on_context_compaction_phase(
        "context.compaction.start",
        {"request_id": "req_c3", "conversation_id": session["id"], "trigger": "pressure"},
    )

    events = (
        await http.get(f"/api/v1/sessions/{session['id']}/events")
    ).json()["items"]
    phases = [event for event in events if event["type"].startswith("context.compaction.")]
    assert phases == []


async def test_only_real_compactions_leave_a_pair(client):
    """同一轮里多次检查 + 一次真压：事件流里只有那一次的两条。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    plugin = harness.kernel.plugins.get("api.v1").instance
    plugin._pending["req_c4"] = {"session_id": session["id"], "turn_id": "sess:req_c4"}

    for _ in range(2):
        plugin._on_context_compaction_phase(
            "context.compaction.start",
            {"request_id": "req_c4", "trigger": "pressure"},
        )
        plugin._on_context_compaction_phase(
            "context.compaction.end",
            {"request_id": "req_c4", "trigger": "pressure", "status": "skipped"},
        )
    plugin._on_context_compaction_phase(
        "context.compaction.start",
        {"request_id": "req_c4", "trigger": "pressure", "previous": True},
    )
    plugin._on_context_compaction_phase(
        "context.compaction.end",
        {
            "request_id": "req_c4",
            "trigger": "pressure",
            "status": "ok",
            "compacted": True,
            "dropped_count": 3,
            "duration_ms": 12,
        },
    )

    events = (
        await http.get(f"/api/v1/sessions/{session['id']}/events")
    ).json()["items"]
    phases = [event["type"] for event in events if event["type"].startswith("context.compaction.")]
    assert phases == ["context.compaction.start", "context.compaction.end"]


async def test_checkpoint_text_is_persisted_for_diagnosis(client):
    """压缩后模型看到的 checkpoint 全文单独落一条事件，供复盘「是不是摘要带歪了」。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    plugin = harness.kernel.plugins.get("api.v1").instance
    plugin._pending["req_c2"] = {"session_id": session["id"], "turn_id": "sess:req_c2"}
    checkpoint = "<compacted-summary>\n摘要\n</compacted-summary>"

    plugin._on_context_compacted(
        "context.compacted",
        {
            "request_id": "req_c2",
            "conversation_id": session["id"],
            "trigger": "pressure",
            "dropped_count": 10,
            "kept_items": 3,
            "summarized": True,
            "summary_chars": 12,
            "checkpoint_text": checkpoint,
        },
    )

    events = (
        await http.get(
            f"/api/v1/sessions/{session['id']}/events?types=context.checkpoint"
        )
    ).json()["items"]
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["text"] == checkpoint
    assert payload["chars"] == len(checkpoint)
    assert payload["request_id"] == "req_c2"

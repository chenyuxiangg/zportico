from __future__ import annotations

import asyncio
import json
from pathlib import Path

from portico.kernel.harness import PluginHarness
from portico.kernel.plugins import PluginState
from portico.kernel.types import StreamEvent, Usage

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "stream_sse"


async def _encoder(tmp_path: Path, **config):
    h = PluginHarness(root=tmp_path)
    await h.start()
    record = await h.load(PLUGIN_DIR, config=config or None)
    assert record.state is PluginState.ACTIVE
    return h, h.kernel.capabilities.get("stream_encoder")


async def _agen(events, delay: float = 0.0):
    for ev in events:
        if delay:
            await asyncio.sleep(delay)
        yield ev


async def _drain(encoder, events, *, generation_id="g1", context=None, delay=0.0) -> bytes:
    chunks = [
        chunk
        async for chunk in encoder.encode(
            _agen(events, delay), generation_id=generation_id, context=context
        )
    ]
    return b"".join(chunks)


async def test_frames_and_client_mapping(tmp_path):
    h, encoder = await _encoder(tmp_path)
    events = [
        StreamEvent(type="start", seq=1, model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", seq=2, index=0, text="你好"),
        StreamEvent(type="usage", seq=3, usage=Usage(input_tokens=10, output_tokens=2, cost_usd=0.01)),
        StreamEvent(type="end", seq=4, finish_reason="stop"),
    ]
    out = await _drain(
        encoder, events, context={"session_id": "s1", "message_id": "m1", "alias": "smart"}
    )
    frames = out.decode().split("\n\n")
    assert frames[0] == (
        'id: 1\nevent: session.started\ndata: '
        '{"session_id":"s1","message_id":"m1","alias":"smart","provider":"fake","model":"fake-model"}'
    )
    assert frames[1] == 'id: 2\nevent: text.delta\ndata: {"index":0,"text":"你好"}'
    assert frames[2].startswith("id: 3\nevent: usage\ndata: {")
    assert '"input_tokens":10' in frames[2] and '"cost_usd":0.01' in frames[2]
    assert frames[3] == 'id: 4\nevent: done\ndata: {"finish_reason":"stop","message_id":"m1"}'
    await h.stop()


async def test_session_started_carries_generation_id(tmp_path):
    """续传需要 generation_id：session.started 必须把它带给客户端。"""
    h, encoder = await _encoder(tmp_path)
    events = [
        StreamEvent(type="start", seq=1, model="m", provider="p"),
        StreamEvent(type="end", seq=2, finish_reason="stop"),
    ]
    out = await _drain(
        encoder, events, context={"session_id": "s1", "message_id": "m1", "generation_id": "s1:req_1"}
    )
    first = json.loads(out.decode().split("\n\n")[0].split("data: ", 1)[1])
    assert first["generation_id"] == "s1:req_1"
    await h.stop()


async def test_tool_and_citation_events(tmp_path):
    h, encoder = await _encoder(tmp_path)
    events = [
        StreamEvent(type="tool_call.delta", seq=1, call_id="c1", name="search", text='{"q":'),
        StreamEvent(
            type="tool_call.done", seq=2, call_id="c1", name="search", arguments={"q": "x"},
            raw={"requires_approval": True},
        ),
        StreamEvent(type="tool.start", seq=3, call_id="c1", name="search", status="running"),
        StreamEvent(type="tool_result", seq=4, call_id="c1", output={"hits": 2}, status="ok"),
        StreamEvent(type="citation", seq=5, citation={"doc_id": "d1", "title": "T", "score": 0.9}),
    ]
    frames = [
        json.loads(f.split("data: ", 1)[1])
        for f in (await _drain(encoder, events)).decode().split("\n\n")
        if f
    ]
    assert frames[0]["arguments"] == '{"q":'
    assert frames[1]["arguments"] == {"q": "x"} and frames[1]["requires_approval"] is True
    assert frames[2]["status"] == "running" and frames[2]["call_id"] == "c1"
    assert frames[3]["output"] == {"hits": 2} and frames[3]["status"] == "ok"
    assert frames[4]["doc_id"] == "d1" and frames[4]["score"] == 0.9
    await h.stop()


async def test_tool_result_frame_carries_the_structured_error(tmp_path):
    """工具失败帧带 `{ name, code, reason? }`：界面按 code 判别（判据 11）。"""
    h, encoder = await _encoder(tmp_path)
    events = [
        StreamEvent(
            type="tool_result",
            seq=1,
            call_id="c1",
            name="bash",
            output="工具 bash 执行失败：炸了",
            status="error",
            error={"name": "bash", "code": "TOOL_FAILED", "reason": "炸了"},
        ),
    ]
    frames = [
        json.loads(f.split("data: ", 1)[1])
        for f in (await _drain(encoder, events)).decode().split("\n\n")
        if f
    ]
    assert frames[0]["error"] == {"name": "bash", "code": "TOOL_FAILED", "reason": "炸了"}
    await h.stop()


async def test_error_event_mapping(tmp_path):
    h, encoder = await _encoder(tmp_path)
    events = [
        StreamEvent(type="error", seq=1, code="upstream_error", message="炸了", retryable=True),
        StreamEvent(type="end", seq=2, finish_reason="error"),
    ]
    out = (await _drain(encoder, events)).decode()
    assert 'event: error\ndata: {"code":"upstream_error","message":"炸了","retryable":true}' in out
    assert '"finish_reason":"error"' in out
    await h.stop()


async def test_replay_returns_frames_after_last_event_id(tmp_path):
    h, encoder = await _encoder(tmp_path)
    events = [StreamEvent(type="text.delta", seq=i, text=str(i)) for i in range(1, 6)]
    await _drain(encoder, events)

    replayed = encoder.replay("g1", 3)
    assert replayed is not None and len(replayed) == 2
    assert replayed[0].startswith(b"id: 4\n")
    assert encoder.replay("unknown-generation", 1) is None
    await h.stop()


async def test_buffer_is_bounded_and_expired_ids_return_none(tmp_path):
    h, encoder = await _encoder(tmp_path, buffer_size=3)
    events = [StreamEvent(type="text.delta", seq=i, text=str(i)) for i in range(1, 6)]
    await _drain(encoder, events)

    assert encoder.replay("g1", 1) is None  # id 2 已经滚出缓冲
    assert len(encoder.replay("g1", 2)) == 3
    await h.stop()


async def test_heartbeat_when_upstream_is_idle(tmp_path):
    h, encoder = await _encoder(tmp_path, heartbeat_s=0.05)
    events = [
        StreamEvent(type="text.delta", seq=1, text="a"),
        StreamEvent(type="end", seq=2, finish_reason="stop"),
    ]
    out = await _drain(encoder, events, delay=0.2)
    assert out.count(b": ping\n\n") >= 2
    assert b"event: done" in out
    await h.stop()


async def test_closing_encoder_cancels_upstream(tmp_path):
    h, encoder = await _encoder(tmp_path)
    closed = False

    async def upstream():
        nonlocal closed
        try:
            yield StreamEvent(type="start", seq=1)
            await asyncio.sleep(5)
            yield StreamEvent(type="end", seq=2, finish_reason="stop")
        finally:
            closed = True

    agen = encoder.encode(upstream(), generation_id="g")
    first = await agen.__anext__()
    assert first.startswith(b"id: 1\n")
    await agen.aclose()
    assert closed is True
    await h.stop()

"""契约测试：会话实时流（多端同步）。

- 事件有会话级 stream_seq，`/stream` 按游标推、可续接、可心跳；
- 消息支持 `after_seq` 增量；
- 停止会落 `turn.cancelled` 状态事件；
- resume 抢占同一 call_id 只允许一台设备。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.stream_compact import expand_stream_records
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"


class SlowLLM(FakeLLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        #: 默认正常收尾；只有停止用例把它置 True，让这一轮挂住。
        self.hang = False

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(type="text.delta", index=0, text="你好")
        self.started.set()
        if self.hang:
            await self.release.wait()
        yield StreamEvent(type="usage", usage=Usage(input_tokens=3, output_tokens=1))
        yield StreamEvent(type="end", finish_reason="stop")


@pytest.fixture
async def client(make_harness):
    harness = make_harness()
    slow = SlowLLM()
    harness.fake_llm = slow
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, slow
    await harness.stop()


USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}]


def parse_frames(raw: bytes) -> list[dict]:
    frames = []
    for block in raw.decode("utf-8", "replace").split("\n\n"):
        event = None
        data = None
        ident = None
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
            elif line.startswith("id: "):
                ident = line[4:]
        if event:
            frames.append({"event": event, "data": json.loads(data or "{}"), "id": ident})
    return frames


def stream_text(frames: list[dict]) -> str:
    """同步流里的正文来自 assistant.stream；从 compact records 展开。"""
    text = ""
    for frame in frames:
        if frame.get("event") != "assistant.stream":
            continue
        for chunk in expand_stream_records(frame["data"].get("records") or []):
            if chunk["type"] == "text.delta":
                text += chunk["text"]
    return text


async def test_stream_replays_by_cursor_and_resumes(client):
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    # once=true：补齐当前积压就结束，便于测试与「一次性追赶」
    raw = (
        await asyncio.wait_for(
            http.get(f"/api/v1/sessions/{session['id']}/stream", params={"after": 0, "once": True}),
            timeout=10,
        )
    ).content
    frames = parse_frames(raw)
    assert frames[0]["event"] == "stream.ready"
    ids = [int(f["id"]) for f in frames[1:]]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    assert stream_text(frames) == "你好"

    # 从中间续接：只拿到游标之后的事件，正文不重复
    mid = ids[len(ids) // 2]
    raw = (
        await http.get(
            f"/api/v1/sessions/{session['id']}/stream", params={"after": mid, "once": True}
        )
    ).content
    tail = parse_frames(raw)
    assert all(int(f["id"]) > mid for f in tail[1:])
    assert stream_text(tail) == ""


async def test_stream_ready_reports_cursor_and_types_filter(client):
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    raw = (
        await http.get(
            f"/api/v1/sessions/{session['id']}/stream",
            params={"after": 0, "types": "usage", "once": True},
        )
    ).content
    frames = parse_frames(raw)
    assert [f["event"] for f in frames] == ["stream.ready", "usage"]
    assert frames[0]["data"]["latest_stream_seq"] >= int(frames[1]["id"])


async def test_messages_after_seq_returns_only_new_rows(client):
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})
    all_rows = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
    assert all("seq" in row for row in all_rows)
    first = all_rows[0]["seq"]

    rest = (
        await http.get(
            f"/api/v1/sessions/{session['id']}/messages", params={"after_seq": first}
        )
    ).json()["items"]
    assert [row["id"] for row in rest] == [row["id"] for row in all_rows[1:]]


async def test_stop_emits_turn_cancelled_state_event(client):
    http, slow = client
    slow.hang = True
    session = (await http.post("/api/v1/sessions", json={})).json()

    async def consume() -> None:
        try:
            response = await http.post(
                "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
            )
            await response.aread()
        except Exception:  # noqa: BLE001
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(slow.started.wait(), timeout=10)
    await http.post("/api/v1/chat/stop", json={"session_id": session["id"], "requested_by": "iPhone"})
    await asyncio.wait_for(task, timeout=10)
    await asyncio.sleep(0.2)

    raw = (
        await http.get(
            f"/api/v1/sessions/{session['id']}/stream",
            params={"after": 0, "types": "turn.cancelled", "once": True},
        )
    ).content
    frames = parse_frames(raw)
    assert [f["event"] for f in frames[1:]] == ["turn.cancelled"]
    assert frames[1]["data"]["requested_by"] == "iPhone"
    assert frames[1]["data"]["requested_by"] == "iPhone"


async def test_resume_claim_allows_only_one_device(client):
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    payload = {"session_id": session["id"], "call_id": "call_x", "requested_by": "desktop"}
    first = await http.post("/api/v1/chat/resume-claim", json=payload)
    assert first.status_code == 200, first.text
    assert first.json()["claim_token"]

    second = await http.post(
        "/api/v1/chat/resume-claim",
        json={"session_id": session["id"], "call_id": "call_x", "requested_by": "iPhone"},
    )
    assert second.status_code == 409
    assert "另一台设备" in second.json()["error"]["message"]

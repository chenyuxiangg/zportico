"""契约测试：服务端停止（POST /chat/stop）与会话运行状态。

`abort` 本地连接只是不再写响应，网关仍会把整轮跑完；刷新过页面时前端连连接
都没有。所以停止必须由服务端 cancel 掉正在执行的那一轮。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

USER_ITEMS = [
    {"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}
]


class SlowLLM(FakeLLMProvider):
    """吐一段文本后挂住，直到测试放手（或被取消）。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(type="text.delta", index=0, text="开始")
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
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
            yield http, harness, slow
    await harness.stop()


async def test_chat_stop_cancels_running_turn(client):
    http, _, slow = client
    session = (await http.post("/api/v1/sessions", json={})).json()

    async def consume() -> None:
        try:
            response = await http.post(
                "/api/v1/chat/stream",
                json={"session_id": session["id"], "items": USER_ITEMS},
            )
            await response.aread()
        except Exception:  # noqa: BLE001 - 取消时连接被掐断是预期结果
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(slow.started.wait(), timeout=10)

    status = (await http.get(f"/api/v1/sessions/{session['id']}/status")).json()
    assert status["running"] is True
    assert status["request_id"]

    stopped = (await http.post("/api/v1/chat/stop", json={"session_id": session["id"]})).json()
    assert stopped["stopped"] is True
    assert stopped["request_id"] == status["request_id"]

    await asyncio.wait_for(task, timeout=10)
    assert slow.cancelled is True
    await asyncio.sleep(0.3)  # finalize 的收尾任务落库

    assert (await http.get(f"/api/v1/sessions/{session['id']}/status")).json()["running"] is False
    rows = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
    assert [row["status"] for row in rows if row["role"] == "assistant"] == ["cancelled"]


async def test_chat_stop_when_idle(client):
    http, _, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    body = (await http.post("/api/v1/chat/stop", json={"session_id": session["id"]})).json()
    assert body["stopped"] is False
    assert body["request_id"] is None


async def test_chat_stop_requires_session(client):
    http, _, _ = client
    response = await http.post("/api/v1/chat/stop", json={})
    assert response.status_code == 400

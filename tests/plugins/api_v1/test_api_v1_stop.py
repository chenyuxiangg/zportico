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
TOOL_DIR = REPO_ROOT / "plugins" / "tool_runtime"
STATE_DIR = REPO_ROOT / "plugins" / "agent_state"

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


class GoalRoundLLM(FakeLLMProvider):
    """第 `hang_from` 次调用起挂住；之前的调用都只回一句文本（stop）。

    hang_from=2：人类轮次正常收尾 → 网关排起 goal round → goal round 挂住等停；
    hang_from=1：第一轮（人类轮次）就挂住，用来验证停普通轮次不会动 goal。
    """

    def __init__(self, hang_from: int = 2) -> None:
        super().__init__()
        self.calls = 0
        self.hang_from = hang_from
        self.started = asyncio.Event()
        self.cancelled = False

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        self.calls += 1
        if self.calls < self.hang_from:
            yield StreamEvent(type="start", model="fake-model", provider="fake")
            yield StreamEvent(type="text.delta", index=0, text="先停一下。")
            yield StreamEvent(type="usage", usage=Usage(input_tokens=3, output_tokens=1))
            yield StreamEvent(type="end", finish_reason="stop")
            return
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(type="text.delta", index=0, text="开始")
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


@pytest.fixture
async def goal_client(make_harness):
    harness = make_harness()
    llm = GoalRoundLLM()
    harness.fake_llm = llm
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        await harness.load(TOOL_DIR)
        await harness.load(STATE_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as http:
            yield http, harness, llm
    await harness.stop()


async def _wait_for(predicate, *, timeout: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("等待条件超时")
        await asyncio.sleep(0.01)


async def test_stop_goal_round_pauses_goal_and_reports_it(goal_client):
    """停掉一个 goal round：cancel → pause，且 /chat/stop 要如实告诉调用方。"""
    http, harness, llm = goal_client
    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    state.create_goal(session["id"], objective="把开发做完", max_rounds=5)

    # 人类轮次正常收尾 → 网关按 goal round driver 排起下一轮；那轮的模型调用挂住。
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    await response.aread()
    await asyncio.wait_for(llm.started.wait(), timeout=10)

    stopped = (await http.post("/api/v1/chat/stop", json={"session_id": session["id"]})).json()
    assert stopped["stopped"] is True
    assert stopped["goal_paused"] is True

    # 取消要真的把 goal 置为 paused（管线 finally / turn.end 决策里的 pause_on_cancel）。
    await _wait_for(lambda: (goal := state.get_goal(session["id"])) is not None and goal.phase == "paused")
    assert llm.cancelled is True


async def test_stop_human_turn_also_pauses_active_goal(goal_client):
    """取消任何一轮都会 cancel → pause：普通轮次被停也会把 active goal 置 paused。

    界面不能只在「停的是 goal round」时才提示——这里锁住这个口径。
    """
    http, harness, llm = goal_client
    llm.hang_from = 1
    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    state.create_goal(session["id"], objective="把开发做完", max_rounds=5)

    async def consume() -> None:
        try:
            response = await http.post(
                "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
            )
            await response.aread()
        except Exception:  # noqa: BLE001 - 取消时连接被掐断是预期结果
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(llm.started.wait(), timeout=10)

    stopped = (await http.post("/api/v1/chat/stop", json={"session_id": session["id"]})).json()
    assert stopped["stopped"] is True
    assert stopped["goal_paused"] is True
    await asyncio.wait_for(task, timeout=10)

    await _wait_for(lambda: (goal := state.get_goal(session["id"])) is not None and goal.phase == "paused")


async def test_stop_without_goal_reports_no_goal_pause(goal_client):
    """没有 goal 时 /chat/stop 不能谎报「目标已暂停」。"""
    http, _, llm = goal_client
    llm.hang_from = 1
    session = (await http.post("/api/v1/sessions", json={})).json()

    async def consume() -> None:
        try:
            response = await http.post(
                "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
            )
            await response.aread()
        except Exception:  # noqa: BLE001 - 取消时连接被掐断是预期结果
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(llm.started.wait(), timeout=10)

    stopped = (await http.post("/api/v1/chat/stop", json={"session_id": session["id"]})).json()
    assert stopped["stopped"] is True
    assert stopped["goal_paused"] is False
    await asyncio.wait_for(task, timeout=10)

"""契约测试：单轮预算暂停与压缩结果的 turn 内复用。

两件事都在管线里，但都要跟工具循环一起才看得出来：

- 预算：跑完一轮模型+工具才检查；超了就停，输出一份带账单/进度/选项的报告，
  并以 `finish_reason=budget` 结束（不是失败，也不自动续跑）。
- 压缩：同一个 turn 里第二次压缩必须拿到上一次的结果（`previous`），
  由压缩插件决定要不要改写前缀——每压一次缓存全失效，很贵。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.compaction import CompactionResult
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"
TOOL_DIR = REPO_ROOT / "plugins" / "tool_runtime"

USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}]


class ScriptedLLM(FakeLLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[list[StreamEvent]] = []
        self.rounds = 0

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        script = self.scripts[min(self.rounds, len(self.scripts) - 1)]
        self.rounds += 1
        for ev in script:
            yield ev.model_copy(deep=True)


def tool_call_script(call_id: str, name: str, arguments: dict[str, Any]) -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="tool_call.done", call_id=call_id, name=name, arguments=arguments),
        StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1)),
        StreamEvent(type="end", finish_reason="tool_calls"),
    ]


def text_script(text: str) -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text=text),
        StreamEvent(type="usage", usage=Usage(input_tokens=7, output_tokens=3)),
        StreamEvent(type="end", finish_reason="stop"),
    ]


def parse_sse(raw: bytes) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw.decode("utf-8").split("\n\n"):
        if not block.strip() or block.lstrip().startswith(":"):
            continue
        frame: dict[str, Any] = {"data": {}}
        for line in block.splitlines():
            if line.startswith("id: "):
                frame["id"] = int(line[4:])
            elif line.startswith("event: "):
                frame["event"] = line[7:]
            elif line.startswith("data: "):
                frame["data"] = json.loads(line[6:])
        frames.append(frame)
    return frames


@pytest.fixture
async def client(make_harness):
    harness = make_harness()
    harness.fake_llm = ScriptedLLM()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        await harness.load(TOOL_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def _ask(http: httpx.AsyncClient, session_id: str) -> tuple[list[dict], list[dict]]:
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session_id, "items": USER_ITEMS}
    )
    assert response.status_code == 200, response.text
    frames = parse_sse(response.content)
    messages = (await http.get(f"/api/v1/sessions/{session_id}/messages")).json()["items"]
    return frames, messages


# ---------- 单轮预算 ----------


async def test_turn_budget_pauses_with_a_useful_report(client):
    http, harness = client
    harness.kernel.config.agent.max_turn_input_tokens = 12
    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script("c1", "echo", {"text": "a"}),
        tool_call_script("c2", "echo", {"text": "b"}),
        tool_call_script("c3", "echo", {"text": "c"}),
        text_script("不该跑到这里"),
    ]
    paused: list[dict[str, Any]] = []
    harness.kernel.events.subscribe("budget.paused", lambda name, payload: paused.append(payload))

    session = (await http.post("/api/v1/sessions", json={})).json()
    frames, messages = await _ask(http, session["id"])

    # 3 轮（每轮 5 token）之后才超 12：检查点在一轮结束时，已做完的事不白费。
    assert llm.rounds == 3
    assert paused and paused[0]["rounds"] == 3
    assert paused[0]["limits"]["max_input_tokens"] == 12
    assert paused[0]["usage"]["input_tokens"] == 15

    done = [frame["data"] for frame in frames if frame.get("event") == "done"]
    assert done[-1]["finish_reason"] == "budget"

    report = "\n".join(
        part.get("text") or ""
        for message in messages
        if message["role"] == "assistant"
        for part in message.get("content") or []
    )
    # 报告要能直接回答问题：花了多少、上限多少、怎么继续。
    assert "单轮预算用完" in report
    assert "输入 15 token" in report
    assert "输入 12 token" in report
    assert "`继续`" in report and "`先收尾`" in report


async def test_turn_budget_reports_files_and_rounds(client):
    http, harness = client
    harness.kernel.config.agent.max_turn_input_tokens = 8
    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script("c1", "echo", {"text": "a"}),
        tool_call_script("c2", "echo", {"text": "b"}),
        text_script("结束"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    frames, _ = await _ask(http, session["id"])

    done = [frame["data"] for frame in frames if frame.get("event") == "done"]
    assert done[-1]["finish_reason"] == "budget"
    text = "".join(
        frame["data"].get("text", "") for frame in frames if frame.get("event") == "text.delta"
    )
    assert "再跑 20 轮约" in text


class DisconnectAfter:
    """读到第 N 个分块后向应用发 http.disconnect。"""

    def __init__(self, app: Any, after: int = 1) -> None:
        self.app = app
        self.after = after
        self.chunks = 0
        self.disconnected = False
        self.body_done = False
        self.completed = False

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        async def send_wrapper(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.body":
                if message.get("more_body"):
                    self.chunks += 1
                    if self.chunks >= self.after:
                        self.disconnected = True
                else:
                    self.completed = True
            await send(message)

        async def receive_wrapper() -> dict[str, Any]:
            if not self.body_done:
                message = await receive()
                if message["type"] == "http.request" and not message.get("more_body", False):
                    self.body_done = True
                return message
            while not self.disconnected:
                await asyncio.sleep(0.005)
            return {"type": "http.disconnect"}

        await self.app(scope, receive_wrapper, send_wrapper)
        if not self.completed:
            await send({"type": "http.response.body", "body": b"", "more_body": False})


class HeldToolLLM(FakeLLMProvider):
    """第一轮挂住等测试放行；断连后再继续跑工具循环。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.rounds = 0

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        if self.rounds == 0:
            self.rounds = 1
            yield StreamEvent(type="start", model="fake-model", provider="fake")
            yield StreamEvent(type="text.delta", index=0, text="思考中")
            self.started.set()
            await self.release.wait()
            yield StreamEvent(
                type="tool_call.done",
                call_id="c1",
                name="echo",
                arguments={"text": "a"},
            )
            yield StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1))
            yield StreamEvent(type="end", finish_reason="tool_calls")
            return
        self.rounds += 1
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(type="text.delta", index=0, text="不该跑到这里")
        yield StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1))
        yield StreamEvent(type="end", finish_reason="stop")


async def test_detached_turn_uses_detached_budget(make_harness):
    """断连后这一轮继续跑，但按掉线预算收紧：到轮边界停下并解释原因。"""
    harness = make_harness()
    llm = HeldToolLLM()
    harness.fake_llm = llm
    harness.register_fakes()
    # 全局不限制；掉线预算 1 token：第一轮 5 token 已经超了。
    harness.kernel.config.agent.max_turn_input_tokens = 0
    harness.kernel.config.agent.detached_max_turn_input_tokens = 1
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        await harness.load(TOOL_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            session_id = (await http.post("/api/v1/sessions", json={})).json()["id"]
            # 断连只用于这一条对话请求；同一个 DisconnectAfter 不能复用（它是按连接一次性状态）。
            cut = DisconnectAfter(app, after=1)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cut), base_url="http://test"
            ) as cut_http:
                response = await cut_http.post(
                    "/api/v1/chat/stream",
                    json={"session_id": session_id, "items": USER_ITEMS},
                )
            assert response.status_code == 200
            await asyncio.wait_for(llm.started.wait(), timeout=10)

            status = (await http.get(f"/api/v1/sessions/{session_id}/status")).json()
            assert status["detached"] is True
            # 放行：工具跑完，第二轮之前的预算门看到掉线，按 1 token 收紧。
            llm.release.set()

            report = ""
            for _ in range(200):
                items = (
                    await http.get(f"/api/v1/sessions/{session_id}/messages")
                ).json()["items"]
                for item in items:
                    if item["role"] != "assistant":
                        continue
                    report = "".join(
                        str(part.get("text") or "") for part in item.get("content") or []
                    )
                if report:
                    break
                await asyncio.sleep(0.02)
            assert "单轮预算用完" in report
            assert "掉线预算" in report
            assert "不该跑到这里" not in report
    await harness.stop()


# ---------- 压缩结果在 turn 内复用 ----------


class SpyCompactor:
    """记录每次压缩收到的 previous；第一次真的压，之后都复用。"""

    def __init__(self) -> None:
        self.calls: list[CompactionResult | None] = []

    async def compact(
        self,
        req: Any,
        *,
        deployment: Any = None,
        trigger: str = "pressure",
        previous: CompactionResult | None = None,
    ) -> CompactionResult:
        self.calls.append(previous)
        if previous is None and trigger == "pressure":
            return CompactionResult(
                request=req,
                dropped=[{"index": 0, "type": "message", "role": "user"}],
                kept_items=len(req.items),
                estimated_tokens_before=100,
                estimated_tokens_after=50,
                context_window=1000,
                trigger="pressure",
            )
        return CompactionResult(request=req, trigger="pressure")


async def test_pipeline_reuses_compaction_within_a_turn(client):
    http, harness = client
    spy = SpyCompactor()
    harness.provide("context_compactor", spy, plugin_id="test.spy_compactor")
    harness.kernel.config.agent.max_turn_input_tokens = 0

    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script("c1", "echo", {"text": "a"}),
        tool_call_script("c2", "echo", {"text": "b"}),
        tool_call_script("c3", "echo", {"text": "c"}),
        text_script("完成"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, session["id"])

    # 4 轮模型调用 → 4 次压缩检查；第一次没有 previous，之后都带着上一次的结果。
    assert len(spy.calls) == 4
    assert spy.calls[0] is None
    assert all(call is not None for call in spy.calls[1:])

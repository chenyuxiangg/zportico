"""契约测试：停滞看门狗（只读不写的空转拦截）。

连续 `stall_reminder_rounds` 个工具回合没有写文件 / 没有推进 todo / 没有新建文件
就注入提醒；再连续到 `stall_stop_rounds` 就按 `finish_reason=stalled` 收尾并给
出进度报告。写文件或 todo 真正变化会清零计数。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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

USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "改代码"}]}]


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


def echo_script(call_id: str) -> list[StreamEvent]:
    """只读回合：echo 不产生任何文件/todo 变化。"""
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="tool_call.done", call_id=call_id, name="echo", arguments={"text": "读"}),
        StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1)),
        StreamEvent(type="end", finish_reason="tool_calls"),
    ]


def todo_script(call_id: str) -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(
            type="tool_call.done",
            call_id=call_id,
            name="todo_write",
            arguments={
                "todos": [
                    {"id": "1", "content": "改代码", "status": "in_progress"},
                ]
            },
        ),
        StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1)),
        StreamEvent(type="end", finish_reason="tool_calls"),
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


def has_stall_reminder(req: Any) -> bool:
    return any(
        item.role == "system" and "[停滞提醒]" in item.text()
        for item in req.items
    )


@pytest.fixture
async def client(make_harness):
    harness = make_harness()
    llm = ScriptedLLM()
    harness.fake_llm = llm
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        await harness.load(TOOL_DIR)
        await harness.load(STATE_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness, llm
    await harness.stop()


async def _ask(http: httpx.AsyncClient, session_id: str) -> tuple[list[dict], list[dict]]:
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session_id, "items": USER_ITEMS}
    )
    assert response.status_code == 200, response.text
    frames = parse_sse(response.content)
    messages = (await http.get(f"/api/v1/sessions/{session_id}/messages")).json()["items"]
    return frames, messages


def _report(messages: list[dict]) -> str:
    return "\n".join(
        "".join(str(part.get("text") or "") for part in item.get("content") or [])
        for item in messages
        if item["role"] == "assistant" and item["status"] == "stalled"
    )


async def test_stalled_turn_stops_with_progress_report(client):
    http, harness, llm = client
    harness.kernel.config.agent.stall_reminder_rounds = 2
    harness.kernel.config.agent.stall_stop_rounds = 4
    llm.scripts = [echo_script("c1")]

    paused: list[dict[str, Any]] = []
    harness.kernel.events.subscribe("stall.paused", lambda name, payload: paused.append(payload))
    progress: list[dict[str, Any]] = []
    harness.kernel.events.subscribe(
        "turn.progress", lambda name, payload: progress.append(payload)
    )

    session = (await http.post("/api/v1/sessions", json={})).json()
    frames, messages = await _ask(http, session["id"])

    # 4 个回合后停：不再发第 5 次模型请求。
    assert llm.rounds == 4
    assert paused and paused[0]["rounds"] == 4
    assert paused[0]["stall_rounds"] == 4
    assert paused[0]["files"] == []
    assert progress[-1]["round"] == 4
    assert progress[-1]["tool_calls"] == 4
    assert progress[-1]["written_files"] == 0
    assert progress[-1]["stall_rounds"] == 4

    done = [frame["data"] for frame in frames if frame.get("event") == "done"]
    assert done[-1]["finish_reason"] == "stalled"

    report = _report(messages)
    assert "没有产生写操作" in report
    assert "停滞看门狗" in report
    assert "没有修改任何文件" in report
    assert "`只做 <文件>`" in report

    # 第 2 个回合后注入提醒，第 3 次模型请求能看到；第 2 次请求之前没有。
    assert not has_stall_reminder(llm.requests[1])
    assert has_stall_reminder(llm.requests[2])

    # 轮次索引把这一轮标成 stalled，而不是普通完成。
    turns = (await http.get(f"/api/v1/sessions/{session['id']}/turns")).json()["items"]
    assert turns[-1]["status"] == "stalled"


async def test_progress_resets_stall_counter(client):
    http, harness, llm = client
    harness.kernel.config.agent.stall_reminder_rounds = 2
    harness.kernel.config.agent.stall_stop_rounds = 4
    # r1 只读；r2 todo 推进 → 清零；r3-r6 再连续 4 个只读回合 → 停。
    llm.scripts = [
        echo_script("c1"),
        todo_script("c2"),
        echo_script("c3"),
        echo_script("c4"),
        echo_script("c5"),
        echo_script("c6"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    frames, messages = await _ask(http, session["id"])

    assert llm.rounds == 6
    done = [frame["data"] for frame in frames if frame.get("event") == "done"]
    assert done[-1]["finish_reason"] == "stalled"
    report = _report(messages)
    assert "没有产生写操作" in report
    # 进度报告要能让人接着干：把 todo 与最后几步带出来。
    assert "改代码" in report
    # r2 的 todo 推进把计数清零，所以提醒出现在 r4 之后（第 5 次请求）。
    assert not has_stall_reminder(llm.requests[3])
    assert has_stall_reminder(llm.requests[4])


async def test_stall_watchdog_can_be_disabled(client):
    http, harness, llm = client
    harness.kernel.config.agent.stall_reminder_rounds = 0
    harness.kernel.config.agent.max_turn_input_tokens = 1
    llm.scripts = [echo_script("c1")]

    session = (await http.post("/api/v1/sessions", json={})).json()
    frames, _ = await _ask(http, session["id"])

    # 关掉看门狗后走原来的单轮预算，不会被误判成 stalled。
    done = [frame["data"] for frame in frames if frame.get("event") == "done"]
    assert done[-1]["finish_reason"] == "budget"
    assert all(not has_stall_reminder(req) for req in llm.requests)

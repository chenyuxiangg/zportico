"""pulse 快照与全局待处理项。

`GET /sessions/{id}/pulse` 一次返回前端轮询需要的全部状态；`GET /pending`
跨会话汇总待审批与待回答，带会话标题、只含仍存在的会话。
"""

from __future__ import annotations

import asyncio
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


class ScriptedLLM(FakeLLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[list[StreamEvent]] = []
        self.rounds = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.hang = False

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        script = self.scripts[min(self.rounds, len(self.scripts) - 1)]
        self.rounds += 1
        for ev in script:
            yield ev.model_copy(deep=True)
            if ev.type == "text.delta":
                self.started.set()
                if self.hang:
                    await self.release.wait()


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


def user_items(text: str) -> list[dict[str, Any]]:
    return [{"type": "message", "role": "user", "content": [{"type": "text", "text": text}]}]


def parse_sse(raw: bytes) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw.decode("utf-8").split("\n\n"):
        if not block.strip() or block.lstrip().startswith(":"):
            continue
        frame: dict[str, Any] = {"data": {}}
        for line in block.splitlines():
            if line.startswith("event: "):
                frame["event"] = line[7:]
            elif line.startswith("data: "):
                frame["data"] = json.loads(line[6:])
        frames.append(frame)
    return frames


def _boot(make_harness, *, with_tools: bool):
    harness = make_harness()
    harness.fake_llm = ScriptedLLM()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    return harness, app


@pytest.fixture
async def client(make_harness):
    harness, app = _boot(make_harness, with_tools=True)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        await harness.load(TOOL_DIR)
        await harness.load(STATE_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787"
        ) as http:
            yield http, harness
    await harness.stop()


@pytest.fixture
async def client_minimal(make_harness):
    harness, app = _boot(make_harness, with_tools=False)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787"
        ) as http:
            yield http, harness
    await harness.stop()


async def _ask(http: httpx.AsyncClient, session_id: str, text: str) -> None:
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session_id, "items": user_items(text)}
    )
    assert response.status_code == 200, response.text
    parse_sse(response.content)


# ---------- /sessions/{id}/pulse ----------


async def test_pulse_shape_matches_status_and_defaults(client_minimal):
    http, _ = client_minimal
    session = (await http.post("/api/v1/sessions", json={})).json()

    pulse_response = await http.get(f"/api/v1/sessions/{session['id']}/pulse")
    assert pulse_response.status_code == 200, pulse_response.text
    pulse = pulse_response.json()
    assert set(pulse) == {
        "status",
        "approvals",
        "questions",
        "goal",
        "todos",
        "inbox",
        "context_health",
    }

    status = (await http.get(f"/api/v1/sessions/{session['id']}/status")).json()
    assert set(pulse["status"]) == set(status)
    assert pulse["status"] == status

    # 没有 tool_runtime / agent_state：各自退化成空值，而不是 501。
    assert pulse["approvals"] == []
    assert pulse["questions"] == []
    assert pulse["goal"] == {"goal": None, "armed": False}
    assert pulse["todos"] == []
    assert pulse["inbox"] == []
    assert pulse["context_health"] == {
        "poisoned": False,
        "poisoned_at": None,
        "filler_degraded_streak": 0,
    }


async def test_pulse_reports_goal_and_todos(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]

    # goal：人工创建后 pulse 里能看到 objective 与 armed。
    goal_session = (await http.post("/api/v1/sessions", json={})).json()
    created = await http.post(
        f"/api/v1/sessions/{goal_session['id']}/goal",
        json={"action": "create", "objective": "把搜索做完"},
    )
    assert created.status_code == 200, created.text
    pulse = (await http.get(f"/api/v1/sessions/{goal_session['id']}/pulse")).json()
    assert pulse["goal"]["goal"]["objective"] == "把搜索做完"
    assert pulse["goal"]["armed"] is True

    # todos：模型写任务树后 pulse 与 /todos 一致。
    llm.scripts = [
        tool_call_script(
            "t1", "todo_write", {"todos": [{"id": "p", "content": "阶段 4", "status": "in_progress"}]}
        ),
        text_script("计划已保存。"),
    ]
    todo_session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, todo_session["id"], "列个计划")
    pulse = (await http.get(f"/api/v1/sessions/{todo_session['id']}/pulse")).json()
    todos = (await http.get(f"/api/v1/sessions/{todo_session['id']}/todos")).json()["items"]
    assert pulse["todos"] == todos
    assert [item["id"] for item in pulse["todos"]] == ["p"]


async def test_pulse_reports_running_approvals_and_inbox(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.hang = True
    llm.scripts = [text_script("慢慢答")]
    session = (await http.post("/api/v1/sessions", json={})).json()

    async def consume() -> None:
        response = await http.post(
            "/api/v1/chat/stream",
            json={"session_id": session["id"], "items": user_items("第一问")},
        )
        await response.aread()

    task = asyncio.create_task(consume())
    await asyncio.wait_for(llm.started.wait(), timeout=10)
    pulse = (await http.get(f"/api/v1/sessions/{session['id']}/pulse")).json()
    assert pulse["status"]["running"] is True
    assert pulse["status"]["running_generation_id"]

    queued = await http.post(
        f"/api/v1/sessions/{session['id']}/inbox", json={"text": "排队的问题"}
    )
    assert queued.status_code == 201, queued.text
    pulse = (await http.get(f"/api/v1/sessions/{session['id']}/pulse")).json()
    assert [item["text"] for item in pulse["inbox"]] == ["排队的问题"]
    assert pulse["inbox"][0]["state"] == "queued"

    llm.release.set()
    await http.post("/api/v1/chat/stop", json={"session_id": session["id"]})
    await asyncio.wait_for(task, timeout=10)

    # 审批：挂起后 pulse 的 approvals 里就是待处理项。
    llm.hang = False
    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]
    approval_session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, approval_session["id"], "读文件")
    pulse = (await http.get(f"/api/v1/sessions/{approval_session['id']}/pulse")).json()
    assert [item["call_id"] for item in pulse["approvals"]] == ["c1"]
    assert pulse["approvals"][0]["status"] == "pending"

    # 提问走 questions，不混进 approvals。
    llm.scripts = [tool_call_script("q1", "ask_user", {"question": "选哪个？"})]
    question_session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, question_session["id"], "问问我")
    pulse = (await http.get(f"/api/v1/sessions/{question_session['id']}/pulse")).json()
    assert [item["call_id"] for item in pulse["questions"]] == ["q1"]
    assert pulse["approvals"] == []


async def test_pulse_unknown_session_is_404(client_minimal):
    http, _ = client_minimal
    response = await http.get("/api/v1/sessions/sess_nope/pulse")
    assert response.status_code == 404


# ---------- GET /pending ----------


async def test_pending_lists_across_sessions_with_titles_and_filters_deleted(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]

    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]
    approval_session = (
        await http.post("/api/v1/sessions", json={"title": "审批会话"})
    ).json()
    await _ask(http, approval_session["id"], "读文件")

    llm.scripts = [tool_call_script("q1", "ask_user", {"question": "选哪个？"})]
    question_session = (
        await http.post("/api/v1/sessions", json={"title": "提问会话"})
    ).json()
    await _ask(http, question_session["id"], "问问我")

    body = (await http.get("/api/v1/pending")).json()
    assert [item["call_id"] for item in body["approvals"]] == ["c1"]
    assert body["approvals"][0]["session_title"] == "审批会话"
    assert body["approvals"][0]["session_id"] == approval_session["id"]
    assert [item["call_id"] for item in body["questions"]] == ["q1"]
    assert body["questions"][0]["session_title"] == "提问会话"
    assert body["questions"][0]["session_id"] == question_session["id"]
    # 与单会话接口同形（只是多了 session_title）
    single = (
        await http.get(f"/api/v1/sessions/{approval_session['id']}/tool-approvals?status=pending")
    ).json()["items"][0]
    assert {key: body["approvals"][0][key] for key in single} == single

    # 删除会话后，它的待处理项不再出现在全局列表里。
    assert (await http.delete(f"/api/v1/sessions/{approval_session['id']}")).status_code == 204
    body = (await http.get("/api/v1/pending")).json()
    assert body["approvals"] == []
    assert [item["call_id"] for item in body["questions"]] == ["q1"]


async def test_pending_is_empty_without_tool_runtime(client_minimal):
    http, _ = client_minimal
    response = await http.get("/api/v1/pending")
    assert response.status_code == 200
    assert response.json() == {"approvals": [], "questions": []}

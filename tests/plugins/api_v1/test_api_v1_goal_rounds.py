"""契约测试：goal round 自动续行（对齐 DSH 的 goal-round driver）。

- 有 active + armed 的 goal 时，模型 stop 后管线追加一条 user 角色的
  `<goal_round>` 指令块并继续同一 turn；
- 轮次额度用满 → 写 `round-limit` blocker 并停；
- max tokens 结束 → 停用续行（disarmed）；
- 没有授权（paused/disarmed）→ 不续行；
- 模型可以在 goal round 里 `update_goal(complete)` 收尾。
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

USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "继续"}]}]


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


def text_script(text: str, finish_reason: str = "stop") -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text=text),
        StreamEvent(type="usage", usage=Usage(input_tokens=7, output_tokens=3)),
        StreamEvent(type="end", finish_reason=finish_reason),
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
        await harness.load(STATE_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as http:
            yield http, harness
    await harness.stop()


def _user_texts(request: Any) -> list[str]:
    return [
        "".join(part.text or "" for part in item.content)
        for item in request.items
        if item.type == "message" and item.role == "user"
    ]


def _role_texts(request: Any, role: str) -> list[str]:
    return [
        "".join(part.text or "" for part in item.content)
        for item in request.items
        if item.type == "message" and item.role == role
    ]


async def _ask(http: httpx.AsyncClient, session_id: str) -> list[dict[str, Any]]:
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session_id, "items": USER_ITEMS}
    )
    assert response.status_code == 200, response.text
    return parse_sse(response.content)


async def test_armed_goal_continues_with_goal_round_prompts(client):
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script("c1", "echo", {"text": "a"}),
        text_script("先停一下。"),
        text_script("又停一下。"),
        text_script("再停一下。"),
    ]
    rounds: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    harness.kernel.events.subscribe("goal.round", lambda name, payload: rounds.append(payload))
    harness.kernel.events.subscribe("goal.blocked", lambda name, payload: blocked.append(payload))

    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    state.create_goal(session["id"], objective="把开发做完", max_rounds=2)

    await _ask(http, session["id"])

    # 1 轮工具 + 3 轮 stop；中间自动开了 goal round 1、2，额度用满后 blocker。
    assert llm.rounds == 4
    assert [item["round"] for item in rounds] == [1, 2]
    assert blocked and blocked[0]["code"] == "round-limit"

    # 每一轮的 goal prompt 都保留在后续请求里（追加式），最后一个请求应当同时带两轮。
    last_user = _user_texts(llm.requests[-1])
    goal_prompts = [text for text in last_user if text.startswith("<goal_round>")]
    assert len(goal_prompts) == 2
    assert "Round: 1/2" in goal_prompts[0]
    assert "Round: 2/2" in goal_prompts[1]
    assert "Objective: " in goal_prompts[0]

    goal = state.get_goal(session["id"])
    assert goal is not None and goal.phase == "blocked"
    assert goal.blocked_code == "round-limit"
    assert state.is_armed(session["id"]) is False


async def test_disarmed_goal_does_not_continue(client):
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [tool_call_script("c1", "echo", {"text": "a"}), text_script("停。")]

    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    state.create_goal(session["id"], objective="x", max_rounds=5)
    state.pause_for_human(session["id"])

    await _ask(http, session["id"])

    assert llm.rounds == 2
    prompts = [text for request in llm.requests for text in _user_texts(request)]
    assert not any(text.startswith("<goal_round>") for text in prompts)


async def test_max_tokens_stops_and_disarms(client):
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script("c1", "echo", {"text": "a"}),
        text_script("写不下了", finish_reason="length"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    state.create_goal(session["id"], objective="x", max_rounds=5)

    await _ask(http, session["id"])

    assert llm.rounds == 2
    assert state.is_armed(session["id"]) is False
    assert state.get_goal(session["id"]).phase == "active"


async def test_model_can_complete_goal_in_a_goal_round(client):
    http, harness = client
    llm = harness.fake_llm
    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    goal = state.create_goal(session["id"], objective="x", max_rounds=5)

    # goal round 1 会把 revision 推到 2，模型据此 complete。
    llm.scripts = [
        tool_call_script("c1", "echo", {"text": "a"}),
        text_script("继续。"),
        tool_call_script(
            "c2",
            "update_goal",
            {
                "goal_id": goal.id,
                "revision": 2,
                "action": "complete",
            },
        ),
        text_script("完成了。"),
    ]

    await _ask(http, session["id"])

    assert llm.rounds == 4
    updated = state.get_goal(session["id"])
    assert updated is not None and updated.phase == "complete"
    assert state.is_armed(session["id"]) is False


async def test_unfinished_todo_continues_after_text_only_stop(client):
    """没有 goal 时，todo 未完成也能把模型从纯文字收尾拉回来。"""
    http, harness = client
    llm = harness.fake_llm
    todo = {"id": "a", "content": "完成阶段 4", "status": "in_progress"}
    llm.scripts = [
        tool_call_script("t1", "todo_write", {"todos": [todo]}),
        text_script("先停一下。"),
        tool_call_script(
            "t2",
            "todo_write",
            {"todos": [{**todo, "status": "completed"}]},
        ),
        text_script("完成了。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, session["id"])

    assert llm.rounds == 4
    # 第二次模型请求（index 2）应当是「文本 stop」之后被未完成提醒拉回的那一轮。
    system_texts = _role_texts(llm.requests[2], "system")
    assert any("未完成提醒" in text for text in system_texts)
    assert any("完成阶段 4" in text for text in system_texts)


async def test_no_unfinished_todo_does_not_continue(client):
    """todo 都完成（或没有 todo）时，纯文字收尾照旧结束，不额外续行。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script("t1", "echo", {"text": "a"}),
        text_script("完成了。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, session["id"])

    assert llm.rounds == 2
    for request in llm.requests:
        assert not any("未完成提醒" in text for text in _role_texts(request, "system"))


async def test_unfinished_continue_respects_the_limit(client):
    """连续纯文字收尾达到 auto_continue_rounds 后不再续行。"""
    http, harness = client
    llm = harness.fake_llm
    harness.kernel.config.agent.auto_continue_rounds = 1
    llm.scripts = [
        tool_call_script(
            "t1",
            "todo_write",
            {"todos": [{"id": "a", "content": "还没做完", "status": "in_progress"}]},
        ),
        text_script("第一次停。"),
        text_script("第二次停。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, session["id"])

    # 1 轮工具 + 1 次自动续行 + 最后一轮达到上限后收尾。
    assert llm.rounds == 3


async def test_model_can_create_goal_from_a_human_turn(client):
    """用户轮次里模型可以 create_goal；随后同一 turn 自动进入 goal round。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script("c1", "create_goal", {"objective": "长任务", "max_goal_rounds": 1}),
        text_script("开始了。"),
        text_script("继续做。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, session["id"])

    state = harness.kernel.capabilities.require("agent_state")
    goal = state.get_goal(session["id"])
    assert goal is not None and goal.rounds_started == 1
    # 额度 1 用完后被 blocked（round-limit）
    assert goal.phase == "blocked"
    assert llm.rounds == 3


async def test_goal_api_resume_pause_and_clear(client):
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    state.create_goal(session["id"], objective="x", max_rounds=5)

    paused = (await http.post(f"/api/v1/sessions/{session['id']}/goal", json={"action": "pause"})).json()
    assert paused["goal"]["phase"] == "paused"
    assert paused["armed"] is False

    resumed = (await http.post(f"/api/v1/sessions/{session['id']}/goal", json={"action": "resume"})).json()
    assert resumed["goal"]["phase"] == "active"
    assert resumed["armed"] is True

    current = (await http.get(f"/api/v1/sessions/{session['id']}/goal")).json()
    assert current["goal"]["rounds_started"] == 0
    assert current["armed"] is True

    cleared = (await http.post(f"/api/v1/sessions/{session['id']}/goal", json={"action": "clear"})).json()
    assert cleared["goal"] is None
    assert state.get_goal(session["id"]) is None

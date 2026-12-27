"""契约测试：goal round 自动续行（对齐 DSH 的 goal-round driver）。

- 有 active + armed 的 goal 时，turn.end 后由网关以新的 user turn 排入
  `<goal_round>` 指令块（对齐 DSH 的 idle/new-turn driver）；
- 0 轮次 = 不设固定上限；显式正数额度用满 → 写 `round-limit` blocker 并停；
- max tokens 结束 → 停用续行（disarmed）；
- 没有授权（paused/disarmed）→ 不续行；
- 模型可以在 goal round 里 `update_goal(complete)` 收尾。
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
from portico.kernel.tooling import ToolCall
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


async def _wait_until(predicate, *, timeout: float = 5.0) -> None:
    """等后台 runner 跑完 goal round（它不在 /chat/stream 的响应体里）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("等待 goal round 超时")
        await asyncio.sleep(0.01)


async def test_armed_goal_continues_with_goal_round_prompts(client):
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script("c1", "echo", {"text": "a"}),
        text_script("先停一下。"),
        text_script("又停一下。"),
        text_script("再停一下。"),
    ]
    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    state.create_goal(session["id"], objective="把开发做完", max_rounds=2)

    await _ask(http, session["id"])
    await _wait_until(
        lambda: llm.rounds >= 4
        and state.get_goal(session["id"]) is not None
        and state.get_goal(session["id"]).phase == "blocked"
    )

    # 1 轮工具 + 3 轮 stop；goal round 1、2 由 turn.end 驱动，额度用满后 blocker。
    assert llm.rounds == 4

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
    await _wait_until(
        lambda: llm.rounds >= 4
        and state.get_goal(session["id"]) is not None
        and state.get_goal(session["id"]).phase == "complete"
    )

    assert llm.rounds == 4
    updated = state.get_goal(session["id"])
    assert updated is not None and updated.phase == "complete"
    assert state.is_armed(session["id"]) is False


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
    await _wait_until(
        lambda: state.get_goal(session["id"]) is not None
        and state.get_goal(session["id"]).phase == "blocked"
    )
    goal = state.get_goal(session["id"])
    assert goal is not None and goal.rounds_started == 1
    # 额度 1 用完后被 blocked（round-limit）
    assert goal.phase == "blocked"
    # 第一轮 2 次（工具 + stop），goal round 1 再 1 次。
    assert llm.rounds == 3


async def test_pending_todos_auto_arm_a_goal(client):
    """用户下一轮发消息时，pending todo 会自动建 goal 并交给 driver。"""
    http, harness = client
    llm = harness.fake_llm
    harness.kernel.config.agent.auto_goal_max_rounds = 1
    todos = [
        {"id": "a", "content": "完成阶段 4", "status": "in_progress"},
        {"id": "b", "content": "跑质量门", "status": "pending"},
    ]
    llm.scripts = [
        tool_call_script("t1", "todo_write", {"todos": todos}),
        text_script("先这样。"),
        text_script("继续做。"),
        text_script("又停一下。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, session["id"])
    state = harness.kernel.capabilities.require("agent_state")
    assert state.get_goal(session["id"]) is None

    # 第二轮（用户又发了一句）在 _prepare_turn 里看到 pending todo，自动建 goal。
    await _ask(http, session["id"])
    await _wait_until(
        lambda: llm.rounds >= 3
        and state.get_goal(session["id"]) is not None
        and state.get_goal(session["id"]).phase == "blocked"
    )

    goal = state.get_goal(session["id"])
    assert goal is not None
    assert goal.max_rounds == 1
    assert goal.rounds_started == 1
    assert "完成阶段 4" in goal.objective
    # 待办来自模型自述，必须标明「未经用户确认」，不能当成用户需求本身。
    assert "未经用户确认" in goal.objective
    assert "以用户原始需求为准" in goal.objective
    assert llm.rounds == 4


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


async def test_goal_api_create(client):
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    created = (
        await http.post(
            f"/api/v1/sessions/{session['id']}/goal",
            json={"action": "create", "objective": "把阶段 4 做完", "max_goal_rounds": 3},
        )
    ).json()
    assert created["goal"]["objective"] == "把阶段 4 做完"
    assert created["goal"]["max_rounds"] == 3
    assert created["goal"]["phase"] == "active"
    assert created["armed"] is True


async def test_todos_api_returns_the_task_tree(client):
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script(
            "t1",
            "todo_write",
            {
                "todos": [
                    {"id": "p", "content": "阶段 4", "status": "in_progress"},
                    {
                        "id": "c",
                        "content": "收件箱列表",
                        "status": "completed",
                        "parent_id": "p",
                    },
                ]
            },
        ),
        text_script("计划已保存。"),
    ]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, session["id"])

    response = await http.get(f"/api/v1/sessions/{session['id']}/todos")
    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["id"] for item in items] == ["p", "c"]
    assert items[1]["parent_id"] == "p"


async def test_degenerate_colon_output_stops_the_turn(client):
    """模型连续吐冒号时，管线直接失败收口，不再把它喂进下一轮。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [text_script("现在直接验证测试路径：" + "：" * 200)]

    session = (await http.post("/api/v1/sessions", json={})).json()
    frames = await _ask(http, session["id"])

    errors = [frame for frame in frames if frame.get("event") == "error"]
    assert errors, frames
    assert errors[0]["data"]["code"] == "output_degenerate"
    assert llm.rounds == 1


async def test_degenerate_output_blocks_an_active_goal(client):
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [text_script("验证：" + "：" * 200)]
    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    state.create_goal(session["id"], objective="长任务", max_rounds=5)

    await _ask(http, session["id"])

    goal = state.get_goal(session["id"])
    assert goal is not None
    assert goal.phase == "blocked"
    assert goal.blocked_code == "output-degenerate"
    assert state.is_armed(session["id"]) is False


async def test_completed_goal_is_recreated_for_the_next_long_task(client):
    """旧 goal 标 complete 之后，同一会话再来的长任务要能重新建 goal。

    线上真实案例（`sess_bff00e72a34648ae`）：goal 在 00:09 标 complete 之后，
    `_auto_arm_goal` 见 goal 非空就无条件 return，后面十三轮再没有续行——
    模型停在半句时也没有任何 driver 把它推起来。
    """
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script(
            "t1",
            "todo_write",
            {
                "todos": [
                    {"id": "1", "content": "改 fs.py", "status": "in_progress"},
                    {"id": "2", "content": "补测试", "status": "pending"},
                ]
            },
        ),
        text_script("先停一下。"),
        text_script("收到，继续。"),
        text_script("又停一下。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")

    # 第 1 轮：落两条 pending todo（此时还没有 goal）。
    await _ask(http, session["id"])
    pending = [
        todo for todo in state.list_todos(session["id"]) if todo.status in ("pending", "in_progress")
    ]
    assert len(pending) >= 2

    # 旧 goal 做完（模型在 goal round 里 complete 的等价形态）。
    old = state.create_goal(session["id"], objective="旧任务", max_rounds=5)
    state.update_goal(
        session["id"],
        goal_id=old.id,
        revision=old.revision,
        action="complete",
        human=True,
        goal_round=True,
    )
    assert state.get_goal(session["id"]).phase == "complete"

    # 第 2 轮：新的长任务进来，应当重新建一个 goal（而不是永远只认第一个）。
    harness.kernel.config.agent.auto_goal_max_rounds = 1
    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "items": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "text", "text": "继续开发：把项目级可访问目录做完"}],
                }
            ],
        },
    )
    assert response.status_code == 200, response.text

    fresh = state.get_goal(session["id"])
    assert fresh is not None
    assert fresh.id != old.id, "旧 goal 已 complete，应当新建而不是复用"
    assert "项目级可访问目录" in fresh.objective


async def test_goal_api_create_accepts_zero_and_rejects_negative(client):
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()

    created = await http.post(
        f"/api/v1/sessions/{session['id']}/goal",
        json={"action": "create", "objective": "不限轮次的长任务", "max_goal_rounds": 0},
    )
    assert created.status_code == 200, created.text
    assert created.json()["goal"]["max_rounds"] == 0

    negative = await http.post(
        f"/api/v1/sessions/{session['id']}/goal",
        json={"action": "create", "objective": "负数", "max_goal_rounds": -1},
    )
    assert negative.status_code == 400
    assert "负数" in negative.text


async def test_auto_goal_defaults_to_no_round_limit(client):
    """默认 auto_goal_max_rounds=0：自动建出的 goal 不设固定上限，多轮后仍 active。"""
    http, harness = client
    llm = harness.fake_llm
    harness.kernel.config.agent.auto_goal_max_rounds = 0
    todos = [
        {"id": "a", "content": "完成阶段 4", "status": "in_progress"},
        {"id": "b", "content": "跑质量门", "status": "pending"},
    ]
    llm.scripts = [
        tool_call_script("t1", "todo_write", {"todos": todos}),
        text_script("先这样。"),
        text_script("继续做。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    await _ask(http, session["id"])
    assert state.get_goal(session["id"]) is None

    # 用户再发一句：pending todo 触发自动建 goal（默认 0 = 不限）。
    await _ask(http, session["id"])
    await _wait_until(
        lambda: (goal := state.get_goal(session["id"])) is not None
        and goal.rounds_started >= 5,
        timeout=10.0,
    )

    goal = state.get_goal(session["id"])
    assert goal is not None
    assert goal.max_rounds == 0
    assert goal.phase == "active"
    assert goal.blocked_code is None
    assert goal.rounds_started >= 5

    # 主动暂停，避免 fixture 结束时后台还在续行。
    state.pause_for_human(session["id"])
    assert state.get_goal(session["id"]).phase == "paused"


async def test_suspended_question_does_not_schedule_goal_round(client):
    """挂起等回答的轮次不算结束：goal 不能借机开新轮把提问顶掉。

    线上案例 `sess_ebc226ac28b04bac`：`ask_user` 提问发出 2 秒后，goal round 开跑，
    `_close_dangling` 把提问收口成「已取消」，用户 14 分钟后回答的是一条已作废的提问。
    """
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script(
            "q1", "ask_user", {"question": "按哪个范围做？", "options": ["A", "B"]}
        )
    ]
    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    state.create_goal(session["id"], objective="把 P2 做完", max_rounds=5)

    await _ask(http, session["id"])
    await asyncio.sleep(0.2)

    assert llm.rounds == 1, "挂起后不该再发模型请求"
    prompts = [text for request in llm.requests for text in _user_texts(request)]
    assert not any(text.startswith("<goal_round>") for text in prompts)

    runtime = harness.kernel.capabilities.require("tool_runtime")
    pending = runtime.list_human_inputs(session_id=session["id"], status="pending")
    assert len(pending) == 1, "提问还要等人回答，不能被收口"
    assert state.get_goal(session["id"]).rounds_started == 0


async def test_pending_approval_blocks_goal_round(client):
    """会话里还有没处理的审批时，正常收尾也不自动续行（否则等于替用户取消）。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [text_script("先停一下。")]
    harness.kernel.config.agent.approval_mode = "manual"
    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    state.create_goal(session["id"], objective="x", max_rounds=5)

    runtime = harness.kernel.capabilities.require("tool_runtime")
    decision = await runtime.decide(
        ToolCall(call_id="stale1", name="read_text_file", arguments={"path": "notes.md"}),
        session_id=session["id"],
        requested_approval=True,
    )
    assert decision.action == "suspend", "前置条件：先留下一条 pending 审批"

    await _ask(http, session["id"])
    await asyncio.sleep(0.2)

    assert llm.rounds == 1
    prompts = [text for request in llm.requests for text in _user_texts(request)]
    assert not any(text.startswith("<goal_round>") for text in prompts)
    assert runtime.list_approvals(session_id=session["id"], status="pending"), "审批还在等"


async def test_no_progress_turn_blocks_the_goal_and_stops(client):
    """单轮无进展熔断：收口后 goal 置 blocked(no-progress)，不再自动排 goal round。

    线上 `sess_a5cb4b6ad9974fd9`：716 轮只取证、不产出，goal 会一路续下去。
    这里把阈值压到 2/4 轮，确认「熔断 → 账单 → blocked → 不续行」整条链路。
    """
    http, harness = client
    llm = harness.fake_llm
    harness.kernel.config.agent.no_progress_nudge_rounds = 2
    harness.kernel.config.agent.no_progress_stop_rounds = 4
    # 同一个「只发工具调用、不写正文」的脚本会一直被复用。
    llm.scripts = [tool_call_script("c1", "echo", {"text": "再查一遍"})]

    session = (await http.post("/api/v1/sessions", json={})).json()
    state = harness.kernel.capabilities.require("agent_state")
    state.create_goal(session["id"], objective="长任务", max_rounds=5)

    frames = await _ask(http, session["id"])
    await _wait_until(
        lambda: state.get_goal(session["id"]) is not None
        and state.get_goal(session["id"]).phase == "blocked"
    )

    goal = state.get_goal(session["id"])
    assert goal is not None
    assert goal.blocked_code == "no-progress"
    assert "没有正文" in (goal.blocked_reason or "")

    # 第 4 轮收口；之后不再有 goal round（llm.rounds 停在 4）。
    await asyncio.sleep(0.2)
    assert llm.rounds == 4
    prompts = [text for request in llm.requests for text in _user_texts(request)]
    assert not any(text.startswith("<goal_round>") for text in prompts)

    done = [frame for frame in frames if frame.get("event") == "done"]
    assert done and done[-1]["data"].get("finish_reason") == "no-progress"
    assert any(
        "没有进展" in (frame["data"].get("text") or "")
        for frame in frames
        if frame.get("event") == "text.delta"
    )

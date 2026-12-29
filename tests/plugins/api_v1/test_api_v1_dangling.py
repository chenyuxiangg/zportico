"""契约测试：模型「只回计划、不调工具」的收尾护栏。

线上真实退化（`sess_bff00e72a34648ae`，2026-12-21 06:51 / 07:14 / 07:19）：
flash 类模型在长上下文里把下一步写成一句以「：」结尾的预告就结束了本轮，
一个 `tool_call` 都没发；内核以前把这种收尾当成正常完成，会话就停在那里，
用户只能自己补一句「然后呢？」。

这里固定四条契约：

- 停在「：」后面且本轮动过工具 → 注入一条 `[续行提醒]`，模型接着调工具；
- 催了 `dangling_nudge_limit` 次仍然只回计划 → 按 `finish_reason=dangling` 收尾，
  并在最后一条正文上留 `suspicious_end` 标记（界面据此提示，不当成失败）；
- `dangling_nudge_limit=0` → 完全关闭，行为回退到改动前；
- 收尾后没有 armed goal 但有 pending todo → 自动建一个短 goal 续行
  （`dangling_auto_continue_rounds` 控制轮次上限，0 = 不续）。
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


def tool_script(call_id: str = "c1") -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="tool_call.done", call_id=call_id, name="echo", arguments={"text": "读"}),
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


def todo_script(call_id: str = "t1") -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(
            type="tool_call.done",
            call_id=call_id,
            name="todo_write",
            arguments={
                "todos": [
                    {"id": "1", "content": "改 fs.py", "status": "in_progress"},
                    {"id": "2", "content": "补测试", "status": "pending"},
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


def has_nudge(req: Any) -> bool:
    return any(item.role == "system" and "[续行提醒]" in item.text() for item in req.items)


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


def _assistant_messages(messages: list[dict]) -> list[dict]:
    return [
        item
        for item in messages
        if item["role"] == "assistant" and (item.get("item_type") or "message") == "message"
    ]


async def test_dangling_plan_is_nudged_and_turn_continues(client):
    http, harness, llm = client
    llm.scripts = [
        tool_script("c1"),
        text_script("我先把 fs.py 改造一下："),
        tool_script("c2"),
        text_script("改完了，下一步补测试。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    frames, messages = await _ask(http, session["id"])

    # 第 2 回合停在冒号后面：注入提醒后模型继续，最终正常收尾。
    assert llm.rounds == 4
    assert not has_nudge(llm.requests[1])
    assert has_nudge(llm.requests[2])
    # 催办请求必须带上模型刚说的那句话；否则模型看不到自己停在哪里，会重说一遍。
    assert any(
        item.role == "assistant" and "我先把 fs.py 改造一下" in item.text()
        for item in llm.requests[2].items
    )

    done = [frame["data"] for frame in frames if frame.get("event") == "done"]
    assert done[-1]["finish_reason"] == "stop"

    # 提醒是系统消息，不落成用户消息，也不给正文打可疑标记。
    assert all(
        not str(item["role"]) == "user" or "续行提醒" not in json.dumps(item["content"], ensure_ascii=False)
        for item in messages
    )
    assert not any(bool((item.get("meta") or {}).get("suspicious_end")) for item in _assistant_messages(messages))


async def test_dangling_plan_stops_after_nudge_limit(client):
    http, harness, llm = client
    harness.kernel.config.agent.dangling_nudge_limit = 2
    llm.scripts = [tool_script("c1"), text_script("先跑一遍测试：")]

    session = (await http.post("/api/v1/sessions", json={})).json()
    frames, messages = await _ask(http, session["id"])

    # 工具回合 + 2 次催促 + 第 3 次仍只回计划 → 收尾，不再发第 5 次请求。
    assert llm.rounds == 4
    assert has_nudge(llm.requests[2]) and has_nudge(llm.requests[3])

    done = [frame["data"] for frame in frames if frame.get("event") == "done"]
    assert done[-1]["finish_reason"] == "dangling"

    tail = _assistant_messages(messages)[-1]
    assert (tail.get("meta") or {}).get("suspicious_end") is True
    assert (tail.get("meta") or {}).get("dangling_nudges") == 2

    # 轨迹里也留了 turn.end 的标记，方便按轮排查。
    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    ends = [event for event in events if event["type"] == "turn.end"]
    assert ends and ends[-1]["payload"].get("suspicious_end") is True
    assert ends[-1]["payload"].get("dangling_nudges") == 2


async def test_dangling_nudge_can_be_disabled(client):
    http, harness, llm = client
    harness.kernel.config.agent.dangling_nudge_limit = 0
    llm.scripts = [tool_script("c1"), text_script("先跑一遍测试：")]

    session = (await http.post("/api/v1/sessions", json={})).json()
    frames, messages = await _ask(http, session["id"])

    # 关闭后行为回退到改动前：停在冒号后面也按 stop 正常收尾。
    assert llm.rounds == 2
    assert not has_nudge(llm.requests[-1])
    done = [frame["data"] for frame in frames if frame.get("event") == "done"]
    assert done[-1]["finish_reason"] == "stop"
    assert not any(bool((item.get("meta") or {}).get("suspicious_end")) for item in _assistant_messages(messages))


async def test_dangling_end_auto_continues_with_short_goal(client):
    http, harness, llm = client
    harness.kernel.config.agent.dangling_nudge_limit = 1
    harness.kernel.config.agent.dangling_auto_continue_rounds = 1
    llm.scripts = [
        todo_script("t1"),
        text_script("测试先跑一遍："),
        text_script("测试先跑一遍："),
        text_script("全部完成。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, session["id"])

    state = harness.kernel.capabilities.require("agent_state")
    loop = asyncio.get_running_loop()
    # 自动续行先建 goal、再跑完这一轮才标 blocked；Linux dev 镜像比本机慢，
    # 只等「goal 出现」会在 phase 还是 active 时提前断言。等到最终态再断言。
    deadline = loop.time() + 10.0
    goal = None
    while True:
        goal = state.get_goal(session["id"])
        if llm.rounds >= 4 and goal is not None and goal.phase == "blocked":
            break
        if loop.time() > deadline:
            raise AssertionError(
                "等待可疑收尾自动续行超时"
                f"（rounds={llm.rounds}, phase={getattr(goal, 'phase', None)}）"
            )
        await asyncio.sleep(0.01)

    # 自动续行建的是一个 1 轮的短 goal：跑完就到 round-limit，不会无限续。
    assert goal is not None
    assert goal.max_rounds == 1
    assert goal.phase == "blocked"
    assert goal.blocked_code == "round-limit"
    # 目标必须以用户原话开头，模型自登记的待办只能跟在后面并标明来源。
    assert goal.objective.startswith("改代码")
    assert "未经用户确认" in goal.objective

    # 续行是以 `<goal_round>` 的新 user turn 排进去的（与 goal driver 同一条路）。
    prompts = [
        "".join(part.text or "" for part in item.content)
        for request in llm.requests
        for item in request.items
        if item.type == "message" and item.role == "user"
    ]
    assert any(text.startswith("<goal_round>") for text in prompts)
    assert any("改 fs.py" in text for text in prompts if text.startswith("<goal_round>"))

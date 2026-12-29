"""契约测试：收尾时把「做完了但没勾」的 todo 收干净。

线上真实案例（`sess_bff00e72a34648ae`）：一轮里功能、测试、提交都做完了，
todo 里还挂着 3 条 pending / in_progress（模型只在开头写过一次 todo，之后没再更新）。
这些陈旧项会被「续行决策」当成还没做完——goal 被重新 arm、可疑收尾续行再开 4 轮。

这里固定四条契约：

- 一轮动过手、todo 还有未完成项 → 收尾前注入一条 `[收尾提醒]`，点名未完成项，
  让模型调 `todo_write` 勾掉；
- 正文以问号收尾（模型在等用户回答）时**仍然提醒**，但换一套说法：只要求把已经
  做完的项标成 completed，不催它继续动手（线上漏账 `sess_ebc226ac28b04bac`：一轮里
  tag 推了、CI 全绿、镜像推了，最后一句反问把提醒整个挡掉，任务树停在 3/4 = 75%）；
- 每轮只提醒一次：模型不理它就直接收尾，不会循环；
- 提醒可以关（`agent.todo_close_reminder=false`），提问收尾这一支也能单独关
  （`agent.todo_close_reminder_on_question=false`），关掉后行为回退到改动前。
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


def tool_script(call_id: str = "c1") -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="tool_call.done", call_id=call_id, name="echo", arguments={"text": "读"}),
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


def todo_script(todos: list[tuple[str, str]], call_id: str = "t1") -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(
            type="tool_call.done",
            call_id=call_id,
            name="todo_write",
            arguments={
                "todos": [
                    {"id": str(index + 1), "content": content, "status": status}
                    for index, (content, status) in enumerate(todos)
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


def has_todo_reminder(req: Any) -> bool:
    return any(item.role == "system" and "[收尾提醒]" in item.text() for item in req.items)


def todo_reminder_text(req: Any) -> str:
    """这一轮请求里 `[收尾提醒]` 的正文（没有则空串）。"""
    return "".join(item.text() for item in req.items if item.role == "system" and "[收尾提醒]" in item.text())


def count_todo_reminders(req: Any) -> int:
    """这一轮请求里 `[收尾提醒]` 出现了几条（提醒注入一次，之后会随历史带到后续请求）。"""
    return sum(1 for item in req.items if item.role == "system" and "[收尾提醒]" in item.text())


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


async def _ask(http: httpx.AsyncClient, session_id: str) -> list[dict[str, Any]]:
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session_id, "items": USER_ITEMS}
    )
    assert response.status_code == 200, response.text
    return parse_sse(response.content)


async def test_finished_todos_are_closed_before_the_turn_ends(client):
    http, harness, llm = client
    state = harness.kernel.capabilities.require("agent_state")
    llm.scripts = [
        todo_script([("改 fs.py", "in_progress"), ("补测试", "pending")]),
        tool_script("c1"),
        text_script("全部完成：改了 fs.py，测试通过。"),
        # 被提醒之后：模型把两项都勾掉。
        todo_script([("改 fs.py", "completed"), ("补测试", "completed")], call_id="t2"),
        text_script("收尾完成。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    frames = await _ask(http, session["id"])

    # 收尾前多跑了一轮：todo_write 之前插入了 [收尾提醒]。
    assert llm.rounds == 5
    assert any(has_todo_reminder(req) for req in llm.requests)
    reminder = next(req for req in llm.requests if has_todo_reminder(req))
    text = todo_reminder_text(reminder)
    assert "改 fs.py" in text and "补测试" in text
    # 普通收尾用的仍是「没做完就继续做」那一套说法（与提问收尾那一支可判别）。
    assert "直接继续做" in text
    # 提醒只让勾 todo，不再要求「再给结论」；模型也不会因为看不到上一句而重写一遍。
    assert "再给结论" not in text
    assert "不要重复、改写或重新总结" in text
    prior_at = [
        index
        for index, item in enumerate(reminder.items)
        if item.role == "assistant" and "全部完成" in item.text()
    ]
    reminder_at = [
        index
        for index, item in enumerate(reminder.items)
        if item.role == "system" and "[收尾提醒]" in item.text()
    ]
    assert prior_at and reminder_at
    assert prior_at[-1] < reminder_at[0]

    todos = state.list_todos(session["id"])
    assert todos and all(todo.status == "completed" for todo in todos)

    done = [frame["data"] for frame in frames if frame.get("event") == "done"]
    assert done[-1]["finish_reason"] == "stop"


async def test_todo_reminder_fires_only_once_per_turn(client):
    """模型不理会提醒时直接收尾：不重复催、不循环。"""
    http, harness, llm = client
    llm.scripts = [
        todo_script([("改 fs.py", "in_progress"), ("补测试", "pending")]),
        tool_script("c1"),
        text_script("做完了。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, session["id"])

    # 第 3 轮收尾时提醒一次（第 4 次请求带上它）；模型只回文本 → 本轮结束。
    assert llm.rounds == 4
    assert sum(1 for req in llm.requests if has_todo_reminder(req)) == 1


async def test_todo_reminder_can_be_disabled(client):
    http, harness, llm = client
    harness.kernel.config.agent.todo_close_reminder = False
    llm.scripts = [
        todo_script([("改 fs.py", "in_progress")]),
        tool_script("c1"),
        text_script("做完了。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, session["id"])

    assert llm.rounds == 3
    assert not any(has_todo_reminder(req) for req in llm.requests)


async def test_todo_reminder_on_question_only_asks_to_tick(client):
    """正文以问号收尾 = 在等用户回答：仍提醒，但只要求勾状态、不催它继续动手。

    线上漏账（`sess_ebc226ac28b04bac`）：一轮里 tag 推了、CI 全绿、镜像推了，
    最后一句「需要我后续跟进吗？」把提醒整个挡掉，任务树停在 3/4 = 75% 再没结过。
    """
    http, harness, llm = client
    state = harness.kernel.capabilities.require("agent_state")
    llm.scripts = [
        todo_script([("改 fs.py", "in_progress")]),
        tool_script("c1"),
        text_script("改完了，要我现在提交吗？"),
        # 被提醒之后：模型只勾状态，不再动手。
        todo_script([("改 fs.py", "completed")], call_id="t2"),
        text_script("收尾。"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    frames = await _ask(http, session["id"])

    assert llm.rounds == 5
    # 提醒只注入一次（第 4 次请求起随历史带到第 5 次），没有任何一次请求里出现两条。
    assert sum(1 for req in llm.requests if has_todo_reminder(req)) == 2
    assert all(count_todo_reminders(req) <= 1 for req in llm.requests)
    text = todo_reminder_text(next(req for req in llm.requests if has_todo_reminder(req)))
    # 只勾状态：点名未完成项、要求 todo_write，并且明确不许继续动手 / 不许改问题。
    assert "改 fs.py" in text and "todo_write" in text
    assert "不要因为这条提醒继续动手" in text
    assert "不要改动你要问的问题" in text
    assert "再给结论" not in text
    assert "不要重复、改写或重新总结" in text
    # 绝不出现催它「继续做」的那套说法——那会把用户的决策点冲掉。
    assert "直接继续做" not in text
    assert "不要只给结论" not in text

    todos = state.list_todos(session["id"])
    assert todos and all(todo.status == "completed" for todo in todos)

    done = [frame["data"] for frame in frames if frame.get("event") == "done"]
    assert done[-1]["finish_reason"] == "stop"


async def test_todo_reminder_on_question_can_be_disabled(client):
    """`agent.todo_close_reminder_on_question=false` → 回退到「问号结尾就不提醒」。"""
    http, harness, llm = client
    harness.kernel.config.agent.todo_close_reminder_on_question = False
    llm.scripts = [
        todo_script([("改 fs.py", "in_progress")]),
        tool_script("c1"),
        text_script("改完了，要我现在提交吗？"),
    ]

    session = (await http.post("/api/v1/sessions", json={})).json()
    await _ask(http, session["id"])

    assert llm.rounds == 3
    assert not any(has_todo_reminder(req) for req in llm.requests)

"""重新生成 / 编辑重发：回溯一轮（`turn.rewound`）。

- 派生层：被回溯轮次的 user / assistant / tool 事件不再进模型历史；
- HTTP 层：回溯最后一轮后重发，旧轮从 `/messages`、`/turns` 消失；
  非最后一轮、生成中、有 pending 审批/提问都返回 409。

旧事件仍留在 `/events` 里供审计（前端自行忽略）。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.storage import migrate
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"
TOOL_DIR = REPO_ROOT / "plugins" / "tool_runtime"

sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_log import (  # noqa: E402
    CORE_EVENT_TYPES,
    DERIVE_VERSION,
    DERIVED_MESSAGES,
    derive_messages,
)
from portico_api_v1_store import SessionStore  # noqa: E402


class ScriptedLLM(FakeLLMProvider):
    """按脚本逐轮返回的假厂商：脚本用完之后重复最后一段。"""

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


def text_script(text: str) -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text=text),
        StreamEvent(type="usage", usage=Usage(input_tokens=7, output_tokens=3)),
        StreamEvent(type="end", finish_reason="stop"),
    ]


def tool_call_script(call_id: str, name: str, arguments: dict[str, Any]) -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="tool_call.done", call_id=call_id, name=name, arguments=arguments),
        StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1)),
        StreamEvent(type="end", finish_reason="tool_calls"),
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


async def _ask(http: httpx.AsyncClient, session_id: str, text: str) -> str:
    """发一轮，返回 generation_id（也就是 turn_id）。"""
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session_id, "items": user_items(text)}
    )
    assert response.status_code == 200, response.text
    frames = parse_sse(response.content)
    assert frames, response.text
    return str(frames[0]["data"]["generation_id"])


def _texts(messages: list[dict[str, Any]], role: str) -> list[str]:
    return [
        "".join(part.get("text") or "" for part in message.get("content") or [])
        for message in messages
        if message.get("role") == role
    ]


# ---------- 派生层 ----------


@pytest.fixture()
def conn(tmp_path: Path):
    connection = sqlite3.connect(tmp_path / "api_v1.db")
    connection.row_factory = sqlite3.Row
    migrate(connection, "api.v1", PLUGIN_DIR / "migrations")
    yield connection
    connection.close()


@pytest.fixture()
def store(conn: sqlite3.Connection) -> SessionStore:
    return SessionStore(conn)


def test_rewind_event_is_a_core_event_type():
    assert "turn.rewound" in CORE_EVENT_TYPES


def test_state_events_do_not_collide_across_sessions(store: SessionStore):
    """状态事件都在 `state` 轮、seq 取负的 stream_seq：唯一索引必须带会话 id。

    回归：两个会话事件数相同时，第二个会话的审批/回溯会撞唯一索引直接 500。
    """
    ids = [str(store.create_session(title=f"会话{i}")["id"]) for i in range(2)]
    for index, sid in enumerate(ids):
        store.add_message(
            session_id=sid,
            role="user",
            content=[{"type": "text", "text": f"q{index}"}],
            turn_id=f"t{index}",
        )
        store.append_state_event(
            session_id=sid,
            type="turn.rewound",
            payload={"turn_id": f"t{index}", "reason": "regenerate"},
        )
    for index, sid in enumerate(ids):
        state = [
            event
            for event in store.log.events(sid)
            if event["type"] == "turn.rewound"
        ]
        assert len(state) == 1
        assert state[0]["payload"]["turn_id"] == f"t{index}"


def test_derive_drops_rewound_turn_but_keeps_new_one(store: SessionStore):
    sid = str(store.create_session(title="回溯")["id"])
    for turn_id, question, answer in (
        ("t1", "第一问", "第一答"),
        ("t2", "第二问", "第二答"),
    ):
        store.add_message(
            session_id=sid,
            role="user",
            content=[{"type": "text", "text": question}],
            turn_id=turn_id,
        )
        store.add_message(
            session_id=sid,
            role="assistant",
            content=[{"type": "text", "text": answer}],
            turn_id=turn_id,
        )
    assert len(derive_messages(store.log.events(sid))) == 4

    # 回溯 t2：状态事件落在 state 轮，payload 里带被作废的 turn_id。
    store.append_state_event(
        session_id=sid,
        type="turn.rewound",
        payload={"turn_id": "t2", "reason": "regenerate"},
    )
    messages = derive_messages(store.log.events(sid))
    assert [m["turn_id"] for m in messages] == ["t1", "t1"]
    assert [m["content"][0]["text"] for m in messages] == ["第一问", "第一答"]

    # 重发的新 turn 正常保留
    store.add_message(
        session_id=sid,
        role="user",
        content=[{"type": "text", "text": "改过的问题"}],
        turn_id="t3",
    )
    store.rebuild_messages(sid)
    rows = store.list_messages(session_id=sid)[0]
    assert [row["turn_id"] for row in rows] == ["t1", "t1", "t3"]
    assert _texts(rows, "user") == ["第一问", "改过的问题"]


def test_derive_ignores_rewind_event_without_turn_id(store: SessionStore):
    sid = str(store.create_session(title="坏回溯")["id"])
    store.add_message(
        session_id=sid,
        role="user",
        content=[{"type": "text", "text": "保留"}],
        turn_id="t1",
    )
    store.append_state_event(session_id=sid, type="turn.rewound", payload={"reason": "edit"})
    messages = derive_messages(store.log.events(sid))
    assert [m["content"][0]["text"] for m in messages] == ["保留"]


def test_old_derived_version_is_rebuilt_with_rewind_applied(store: SessionStore):
    """老库升级：派生版本还是 1 时，ensure_derived 会重建并剔除被回溯轮次。"""
    sid = str(store.create_session(title="升级")["id"])
    for turn_id, text in (("t1", "第一问"), ("t2", "第二问")):
        store.add_message(
            session_id=sid,
            role="user",
            content=[{"type": "text", "text": text}],
            turn_id=turn_id,
        )
    store.append_state_event(
        session_id=sid,
        type="turn.rewound",
        payload={"turn_id": "t2", "reason": "regenerate"},
    )
    # 模拟这次升级之前的派生投影：版本仍是 1，t2 还在 messages 里。
    store.log.mark_derived(
        session_id=sid, name=DERIVED_MESSAGES, version="1", row_count=2
    )
    assert store.log.needs_rebuild(sid)
    store.ensure_derived(sid)

    rows = store.list_messages(session_id=sid)[0]
    assert [row["turn_id"] for row in rows] == ["t1"]
    assert store.log.derived_version(sid) == DERIVE_VERSION


# ---------- HTTP 层 ----------


async def test_rewind_last_turn_then_regenerate_drops_old_turn(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [text_script("第一答"), text_script("第二答"), text_script("第三答")]

    session = (await http.post("/api/v1/sessions", json={})).json()
    first_turn = await _ask(http, session["id"], "第一问")
    second_turn = await _ask(http, session["id"], "第二问")

    turns = (await http.get(f"/api/v1/sessions/{session['id']}/turns")).json()["items"]
    assert [item["turn_id"] for item in turns] == [first_turn, second_turn]

    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "items": user_items("改过的问题"),
            "rewind_turn_id": second_turn,
            "rewind_reason": "edit",
        },
    )
    assert response.status_code == 200, response.text
    new_turn = str(parse_sse(response.content)[0]["data"]["generation_id"])
    assert new_turn not in (first_turn, second_turn)

    messages = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
    assert _texts(messages, "user") == ["第一问", "改过的问题"]
    assert _texts(messages, "assistant") == ["第一答", "第三答"]
    assert second_turn not in {message["turn_id"] for message in messages}

    turns = (await http.get(f"/api/v1/sessions/{session['id']}/turns")).json()["items"]
    assert [item["turn_id"] for item in turns] == [first_turn, new_turn]
    assert [item["first_user_text"] for item in turns] == ["第一问", "改过的问题"]

    # 下一次请求的模型历史里也不再出现被回溯那一轮
    history = [item.text() for item in llm.requests[-1].items]
    assert "第二问" not in history
    assert "第二答" not in history
    assert "改过的问题" in history

    # 审计：旧事件与回溯事件都还在 /events 里
    events_response = await http.get(
        f"/api/v1/sessions/{session['id']}/events", params={"limit": 200}
    )
    assert events_response.status_code == 200, events_response.text
    events = events_response.json()["items"]
    assert any(event["turn_id"] == second_turn for event in events)
    assert any(event["type"] == "turn.rewound" for event in events)


async def test_rewind_non_last_turn_is_conflict(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [text_script("第一答"), text_script("第二答")]
    session = (await http.post("/api/v1/sessions", json={})).json()
    first_turn = await _ask(http, session["id"], "第一问")
    await _ask(http, session["id"], "第二问")

    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "items": user_items("改第一问"),
            "rewind_turn_id": first_turn,
        },
    )
    assert response.status_code == 409
    assert "只能回溯最后一轮" in response.json()["error"]["message"]


async def test_rewind_while_generating_is_conflict(client):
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
    status = (await http.get(f"/api/v1/sessions/{session['id']}/status")).json()
    turn_id = status["running_generation_id"]
    assert turn_id

    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "items": user_items("重发"),
            "rewind_turn_id": turn_id,
        },
    )
    assert response.status_code == 409
    assert "会话正在生成" in response.json()["error"]["message"]

    llm.release.set()
    await http.post("/api/v1/chat/stop", json={"session_id": session["id"]})
    await asyncio.wait_for(task, timeout=10)


async def test_rewind_with_pending_approval_is_conflict(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]
    session = (await http.post("/api/v1/sessions", json={})).json()
    turn_id = await _ask(http, session["id"], "读文件")

    approvals = (
        await http.get(f"/api/v1/sessions/{session['id']}/tool-approvals?status=pending")
    ).json()["items"]
    assert [item["call_id"] for item in approvals] == ["c1"]

    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "items": user_items("重发"),
            "rewind_turn_id": turn_id,
        },
    )
    assert response.status_code == 409
    assert "审批或提问" in response.json()["error"]["message"]


async def test_rewind_with_pending_question_is_conflict(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [tool_call_script("q1", "ask_user", {"question": "选哪个？"})]
    session = (await http.post("/api/v1/sessions", json={})).json()
    turn_id = await _ask(http, session["id"], "问问我")

    questions = (
        await http.get(f"/api/v1/sessions/{session['id']}/human-inputs?status=pending")
    ).json()["items"]
    assert [item["call_id"] for item in questions] == ["q1"]

    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "items": user_items("重发"),
            "rewind_turn_id": turn_id,
        },
    )
    assert response.status_code == 409
    assert "审批或提问" in response.json()["error"]["message"]


async def test_rewind_unknown_turn_is_conflict(client):
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "items": user_items("重发"),
            "rewind_turn_id": "turn_nope",
        },
    )
    assert response.status_code == 409

"""提问通道：agent 向用户提问，等一个**答案**（不是等「准不准执行」）。

提问与审批是两条独立通道：审批有「本会话始终允许」这种粘性授权，提问是一次性
输入。这里钉住的就是这条分界——提问不产生审批记录、不被审批模式影响，
回答后答案原样回灌给模型。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
TOOL_DIR = REPO_ROOT / "plugins" / "tool_runtime"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TOOL_DIR))

USER_ITEMS = [
    {"type": "message", "role": "user", "content": [{"type": "text", "text": "问问我"}]}
]


class ScriptedLLM(FakeLLMProvider):
    """按脚本逐轮返回的假厂商：脚本用完之后重复最后一段。"""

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


def ask_user_script(call_id: str, **arguments: Any) -> list[StreamEvent]:
    args: dict[str, Any] = {"question": "用哪个方案？"}
    args.update(arguments)
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="tool_call.done", call_id=call_id, name="ask_user", arguments=args),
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


def parse_sse(raw: bytes) -> list[dict]:
    """SSE 帧：事件名在 `event:` 行，载荷在 `data:` 行。"""
    frames = []
    for block in raw.decode("utf-8").split("\n\n"):
        lines = block.splitlines()
        data_line = next((ln for ln in lines if ln.startswith("data: ")), None)
        if data_line is None:
            continue
        event_line = next((ln for ln in lines if ln.startswith("event: ")), None)
        payload = json.loads(data_line[len("data: ") :])
        payload["type"] = event_line[len("event: ") :] if event_line else payload.get("type")
        frames.append({"data": payload})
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


def _question_events(store, session_id: str) -> tuple[list[dict], list[dict]]:
    events = store.log.events(session_id)
    asked = [e for e in events if e["type"] == "question/asked"]
    decided = [e for e in events if e["type"] == "question/decided"]
    return asked, decided


async def test_question_suspends_and_is_listed(client):
    """提问挂起时有一条 pending 记录，界面据此渲染可答的卡片。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [ask_user_script("q1", options=["方案 A", "方案 B"])]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    body = (
        await http.get(f"/api/v1/sessions/{session['id']}/human-inputs?status=pending")
    ).json()
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["call_id"] == "q1"
    assert item["question"] == "用哪个方案？"
    assert item["options"] == ["方案 A", "方案 B"]
    assert item["status"] == "pending"
    assert item["answer"] is None


async def test_question_does_not_produce_approval_records(client):
    """提问不是审批：没有审批记录，也不受审批模式影响。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [ask_user_script("q1")]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    approvals = (
        await http.get(f"/api/v1/sessions/{session['id']}/tool-approvals?status=pending")
    ).json()
    assert approvals["items"] == [], "提问不该产生审批记录"

    plugin = harness.kernel.plugins.get("api.v1").instance
    events = plugin.store.log.events(session["id"])
    assert [e for e in events if e["type"] == "approval/asked"] == []
    asked, _ = _question_events(plugin.store, session["id"])
    assert len(asked) == 1
    assert asked[0]["payload"]["call_id"] == "q1"


async def test_answering_resumes_and_model_sees_the_answer(client):
    """回答后恢复那一轮，答案原样回灌给模型。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [ask_user_script("q1"), text_script("好，按方案 A。")]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    pending = (
        await http.get(f"/api/v1/sessions/{session['id']}/human-inputs?status=pending")
    ).json()
    input_id = pending["items"][0]["input_id"]

    response = await http.post(
        f"/api/v1/sessions/{session['id']}/human-inputs/{input_id}/answer",
        json={"answer": "方案 A"},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "answered"
    assert response.json()["answer"] == "方案 A"

    # 恢复那一轮：网关跳过首轮模型调用，直接把答案回填给那次提问。
    await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session["id"], "items": [], "tool_decisions": {"q1": "answered"}},
    )

    # 第二轮请求里能看到答案：模型拿到的是 function_call_output。
    second = llm.requests[1]
    texts = [item.text() for item in second.items]
    assert any("方案 A" in text for text in texts), texts

    plugin = harness.kernel.plugins.get("api.v1").instance
    asked, decided = _question_events(plugin.store, session["id"])
    assert len(asked) == 1
    assert len(decided) == 1
    assert asked[0]["payload"]["call_id"] == decided[0]["payload"]["call_id"] == "q1"
    assert decided[0]["payload"]["answer"] == "方案 A"


async def test_answering_is_idempotent(client):
    """同一个答案重复提交不报错（前端可能重试）。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [ask_user_script("q1")]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})
    input_id = (
        await http.get(f"/api/v1/sessions/{session['id']}/human-inputs?status=pending")
    ).json()["items"][0]["input_id"]

    first = await http.post(
        f"/api/v1/sessions/{session['id']}/human-inputs/{input_id}/answer", json={"answer": "A"}
    )
    second = await http.post(
        f"/api/v1/sessions/{session['id']}/human-inputs/{input_id}/answer", json={"answer": "A"}
    )
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["answer"] == "A"


async def test_answering_unknown_question_is_404(client):
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        f"/api/v1/sessions/{session['id']}/human-inputs/hi_nope/answer", json={"answer": "A"}
    )
    assert response.status_code == 404


async def test_resume_without_answer_is_rejected(client):
    """还没回答就恢复：网关要明确拒绝，而不是让模型拿到空答案。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [ask_user_script("q1")]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    response = await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session["id"], "items": [], "tool_decisions": {"q1": "answered"}},
    )
    assert response.status_code >= 400


async def test_sse_carries_question_payload(client):
    """SSE 上的提问事件带问题正文与候选项（界面据此渲染卡片）。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [ask_user_script("q1", options=["A", "B"])]
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    frames = parse_sse(response.content)
    events = [f["data"] for f in frames]
    human = [e for e in events if e.get("type") == "tool.human_input_required"]
    assert len(human) == 1, [e.get("type") for e in events]
    assert human[0]["meta"]["question"] == "用哪个方案？"
    assert human[0]["meta"]["options"] == ["A", "B"]
    assert human[0]["meta"]["input_id"]


async def test_new_message_cancels_pending_question(client):
    """用户没答就问下一句：提问收口成 HUMAN_INPUT_CANCELLED，记录置 expired。

    线上案例：提问发出 2 秒后被新轮次顶掉，但提问记录仍是 pending，14 分钟后用户
    还能回答它，并触发一次对已收口调用的恢复。
    """
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [ask_user_script("q1"), text_script("好。")]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )

    runtime = harness.kernel.capabilities.require("tool_runtime")
    pending = runtime.list_human_inputs(session_id=session["id"], status="pending")
    assert len(pending) == 1
    input_id = pending[0].input_id

    # 用户没管这条提问，直接发了下一句：悬空的调用必须被收口，否则历史不合法。
    await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )

    closed = [
        item
        for item in llm.requests[-1].items
        if item.type == "function_call_output" and item.call_id == "q1"
    ]
    assert len(closed) == 1
    assert closed[0].vendor["error"]["code"] == "HUMAN_INPUT_CANCELLED"

    records = runtime.list_human_inputs(session_id=session["id"])
    assert [record.status for record in records] == ["expired"]
    assert runtime.list_human_inputs(session_id=session["id"], status="pending") == []

    late = await http.post(
        f"/api/v1/sessions/{session['id']}/human-inputs/{input_id}/answer",
        json={"answer": "A"},
    )
    assert late.status_code == 409, "已经取消的提问不能再答"

"""契约测试：api.v1 的工具面（`/tools`、审批端点、恢复请求、工具条目落库）。

审批挂起意味着**一个 turn 要跨 HTTP 请求存活**：挂起那轮流结束后，批准记录在库里，
下一次请求带着 `tool_decisions` 回来，接着把工具跑完再让模型往下想。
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

USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}]


class ScriptedLLM(FakeLLMProvider):
    """每轮上游调用给一段不同的脚本。"""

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


def events_of(frames: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [f["data"] for f in frames if f.get("event") == name]


async def _boot(make_harness, *, with_tools: bool = True):
    harness = make_harness()
    harness.fake_llm = ScriptedLLM()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    return harness, app, with_tools


@pytest.fixture
async def client(make_harness):
    harness, app, _ = await _boot(make_harness)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        await harness.load(TOOL_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


@pytest.fixture
async def client_without_tools(make_harness):
    harness, app, _ = await _boot(make_harness, with_tools=False)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


# ---------- /tools ----------


async def test_tools_endpoint_lists_registered_tools(client):
    http, _ = client
    body = (await http.get("/api/v1/tools")).json()
    assert [t["name"] for t in body["items"]] == [
        "ask_user",
        "echo",
        "git_merge",
        "git_push_main",
        "git_tag",
        "now",
        "read_text_file",
        "ship",
    ]
    gated = next(t for t in body["items"] if t["name"] == "read_text_file")
    assert gated["requires_approval"] is True
    assert gated["parameters"]["required"] == ["path"]
    # 提问工具不需要审批：它等的是答案，不是许可。
    ask = next(t for t in body["items"] if t["name"] == "ask_user")
    assert ask["requires_approval"] is False
    assert ask["parameters"]["required"] == ["question"]


async def test_tools_endpoint_returns_501_without_runtime(client_without_tools):
    http, _ = client_without_tools
    response = await http.get("/api/v1/tools")
    assert response.status_code == 501
    assert response.json()["error"]["code"] == "not_implemented"


# ---------- 工具执行与条目落库 ----------


async def test_tool_call_round_trip_persists_paired_items(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [tool_call_script("c1", "echo", {"text": "hi"}), text_script("已回显")]

    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    frames = parse_sse(response.content)
    results = events_of(frames, "tool_result")
    assert len(results) == 1
    assert results[0]["call_id"] == "c1"
    assert results[0]["status"] == "ok"

    messages = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "assistant"]

    # 第二轮模型收到的历史里，调用与结果必须成对
    second = llm.requests[1]
    tail = [item.type for item in second.items[-2:]]
    assert tail == ["function_call", "function_call_output"]


async def test_second_round_request_is_recorded_separately(client):
    """工具循环的每一轮模型请求都要留痕，否则回放只看得到其中一轮。"""
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [tool_call_script("c1", "echo", {"text": "hi"}), text_script("已回显")]

    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    turn_id = parse_sse(response.content)[0]["data"]["generation_id"]
    turn = (await http.get(f"/api/v1/sessions/{session['id']}/turns/{turn_id}")).json()
    types = [e["type"] for e in turn["events"]]
    assert types.count("request.bound") == 1
    context = next(e for e in turn["events"] if e["type"] == "turn.context")
    assert context["payload"]["round"] == 1
    # 第二轮带着工具结果
    late = next(e for e in turn["events"] if e["type"] == "request.bound")
    assert late["payload"]["round"] == 2
    assert late["payload"]["request"]["items"][-1]["type"] == "function_call_output"
    # 后续各轮的留痕排在响应事件之后、轨迹账本之前，回放顺序不乱
    response_seqs = [
        e["seq"]
        for e in turn["events"]
        if e["type"] != "request.bound" and 0 < e["seq"] < 1_000_000
    ]
    assert late["seq"] > max(response_seqs)
    assert late["seq"] < 1_000_000 + 1_000


# ---------- 审批挂起与恢复 ----------


async def test_gated_tool_suspends_and_waits_for_approval(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]

    session = (await http.post("/api/v1/sessions", json={})).json()
    frames = parse_sse(
        (
            await http.post(
                "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
            )
        ).content
    )
    pending_events = events_of(frames, "tool.approval_required")
    assert len(pending_events) == 1
    assert pending_events[0]["call_id"] == "c1"
    assert pending_events[0]["name"] == "read_text_file"
    assert not events_of(frames, "tool_result")
    assert llm.rounds == 1

    approvals = (
        await http.get(f"/api/v1/sessions/{session['id']}/tool-approvals?status=pending")
    ).json()["items"]
    assert [a["call_id"] for a in approvals] == ["c1"]
    assert approvals[0]["arguments"] == {"path": "a.md"}


async def test_approval_then_resume_runs_the_tool(client, tmp_path):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    workspace = Path(harness.kernel.config.base_dir) / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "a.md").write_text("文件内容", encoding="utf-8")

    decided = await http.post(
        f"/api/v1/sessions/{session['id']}/tool-approvals/c1", json={"decision": "approve"}
    )
    assert decided.status_code == 200
    assert decided.json()["status"] == "approved"

    llm.scripts = [text_script("读到了")]
    llm.rounds = 0
    llm.requests.clear()
    resumed = await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session["id"], "tool_decisions": {"c1": "approve"}},
    )
    frames = parse_sse(resumed.content)
    results = events_of(frames, "tool_result")
    assert len(results) == 1 and results[0]["status"] == "ok"
    # 恢复请求不重新调首轮模型
    assert llm.rounds == 1
    assert "文件内容" in llm.requests[0].items[-1].text()


async def test_denial_feeds_a_denied_result_back(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    llm.scripts = [text_script("好的")]
    llm.rounds = 0
    llm.requests.clear()
    frames = parse_sse(
        (
            await http.post(
                "/api/v1/chat/stream",
                json={"session_id": session["id"], "tool_decisions": {"c1": "deny"}},
            )
        ).content
    )
    results = events_of(frames, "tool_result")
    assert results and results[0]["status"] == "denied"
    assert llm.requests[0].items[-1].type == "function_call_output"


async def test_always_allow_skips_the_gate_next_time(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    await http.post(
        f"/api/v1/sessions/{session['id']}/tool-approvals/c1", json={"decision": "always"}
    )
    llm.scripts = [text_script("好的"), tool_call_script("c2", "read_text_file", {"path": "b.md"})]
    llm.rounds = 0
    llm.requests.clear()
    await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session["id"], "tool_decisions": {"c1": "always"}},
    )
    # 下一轮再调同一个工具，不再挂起
    llm.scripts = [tool_call_script("c2", "read_text_file", {"path": "b.md"}), text_script("读完")]
    llm.rounds = 0
    llm.requests.clear()
    frames = parse_sse(
        (await http.post("/api/v1/chat/stream", json={"session_id": session["id"]})).content
    )
    assert not events_of(frames, "tool.approval_required")
    assert events_of(frames, "tool_result")


async def test_deciding_twice_conflicts(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    url = f"/api/v1/sessions/{session['id']}/tool-approvals/c1"
    assert (await http.post(url, json={"decision": "approve"})).status_code == 200
    again = await http.post(url, json={"decision": "deny"})
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "conflict"


async def test_unknown_approval_is_404(client):
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        f"/api/v1/sessions/{session['id']}/tool-approvals/ghost", json={"decision": "approve"}
    )
    assert response.status_code == 404


async def test_invalid_decision_is_rejected(client):
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        f"/api/v1/sessions/{session['id']}/tool-approvals/c1", json={"decision": "maybe"}
    )
    assert response.status_code == 422


async def test_resume_with_items_is_rejected(client):
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session["id"], "items": USER_ITEMS, "tool_decisions": {"c1": "approve"}},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


# ---------- 悬空调用收口 ----------


async def test_abandoned_approval_is_closed_before_the_next_request(client):
    """用户没管审批就发新消息：悬空的调用必须先收口，否则厂商会直接 400。"""
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    llm.scripts = [text_script("新话题")]
    llm.rounds = 0
    llm.requests.clear()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    sent = llm.requests[0]
    call_ids = [i.call_id for i in sent.items if i.type == "function_call"]
    answered = [i.call_id for i in sent.items if i.type == "function_call_output"]
    assert call_ids and set(call_ids) <= set(answered)

    # 审批记录也被标成过期，不能再批
    again = await http.post(
        f"/api/v1/sessions/{session['id']}/tool-approvals/c1", json={"decision": "approve"}
    )
    assert again.status_code == 409


async def test_messages_are_ordered_by_session_sequence(client):
    """同一轮里连续写入的条目 created_at 可能相同，顺序要靠会话内序号保证。"""
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [tool_call_script("c1", "echo", {"text": "hi"}), text_script("已回显")]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    messages = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "assistant"]
    assert messages[-1]["content"][0]["text"] == "已回显"


async def test_read_only_rounds_do_not_hit_a_stall_watchdog(client):
    """停滞看门狗已移除：一直只读也不会被强行收尾，只受预算/用户停止约束。"""
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    # 30 个只读回合（旧看门狗默认 24 回合就会 stalled），最后正常收尾。
    llm.scripts = [
        tool_call_script(f"c{index}", "echo", {"text": f"读 {index}"}) for index in range(30)
    ]
    llm.scripts.append(text_script("读完了"))

    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    assert response.status_code == 200, response.text

    frames = parse_sse(response.content)
    assert llm.rounds == 31
    done = events_of(frames, "done")
    assert done[-1]["finish_reason"] == "stop"
    report_msgs = [
        item
        for item in (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
        if item.get("status") == "stalled"
    ]
    assert report_msgs == []

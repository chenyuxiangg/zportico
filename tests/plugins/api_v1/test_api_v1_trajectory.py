"""契约测试：轨迹事件（ADE M4-a）。

一轮生成在事件流里留下完整账本：turn.start → step.start/step.end（每个模型回合）
→ tool.call/tool.result（每次工具）→ turn.end；消息带 turn_id，可按轮分组回放。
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


def text_script(text: str, usage: Usage | None = None) -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text=text),
        StreamEvent(type="usage", usage=usage or Usage(input_tokens=7, output_tokens=3)),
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


async def _run(http: httpx.AsyncClient, harness, *, items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": items or USER_ITEMS}
    )
    assert response.status_code == 200, response.text
    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    return {"session_id": session["id"], "events": events, "harness": harness}


TRAJECTORY_TYPES = {"turn.start", "step.start", "step.end", "tool.call", "tool.result", "turn.end"}


def types_of(events: list[dict[str, Any]]) -> list[str]:
    return [event["type"] for event in events]


def trajectory_of(events: list[dict[str, Any]]) -> list[str]:
    """只取轨迹事件（request.bound 也排在轮末，但它不是账本行）。"""
    return [event["type"] for event in events if event["type"] in TRAJECTORY_TYPES]


async def test_single_turn_has_start_step_and_end(client):
    http, harness = client
    harness.fake_llm.scripts = [text_script("你好")]
    result = await _run(http, harness)
    types = types_of(result["events"])
    assert types.count("turn.start") == 1
    assert types.count("turn.end") == 1
    assert types.count("step.start") == 1
    assert types.count("step.end") == 1
    # 轨迹行都在轮末区间，且顺序与真实发生一致
    assert trajectory_of(result["events"]) == ["turn.start", "step.start", "step.end", "turn.end"]


async def test_step_end_carries_timing_and_usage(client):
    http, harness = client
    harness.fake_llm.scripts = [text_script("你好", Usage(input_tokens=11, output_tokens=4, cached_tokens=2))]
    result = await _run(http, harness)
    step_end = next(e for e in result["events"] if e["type"] == "step.end")
    payload = step_end["payload"]
    assert payload["round"] == 1
    assert payload["duration_ms"] >= 0
    assert payload["usage"]["input_tokens"] == 11
    assert payload["usage"]["output_tokens"] == 4
    assert payload["text_chars"] == 2
    assert payload["tool_calls"] == 0


async def test_tool_loop_records_steps_and_tool_events(client):
    """两轮模型 + 一次工具：step 从 1 起编号，tool.call/result 落在两步之间。"""
    http, harness = client
    harness.fake_llm.scripts = [
        tool_call_script("call_1", "echo", {"text": "hi"}),
        text_script("完成"),
    ]
    result = await _run(http, harness)
    types = types_of(result["events"])
    assert types.count("step.start") == 2
    assert types.count("step.end") == 2
    assert types.count("tool.call") == 1
    assert types.count("tool.result") == 1

    steps = [e["payload"]["round"] for e in result["events"] if e["type"] == "step.start"]
    assert steps == [1, 2]
    tool_call = next(e for e in result["events"] if e["type"] == "tool.call")
    assert tool_call["payload"]["name"] == "echo"
    assert tool_call["payload"]["round"] == 1
    tool_result = next(e for e in result["events"] if e["type"] == "tool.result")
    assert tool_result["payload"]["status"] == "ok"
    assert tool_result["payload"]["round"] == 1
    # 顺序：step1.end → tool.call → tool.result → step2.start → turn.end
    assert trajectory_of(result["events"]) == [
        "turn.start",
        "step.start",
        "step.end",
        "tool.call",
        "tool.result",
        "step.start",
        "step.end",
        "turn.end",
    ]


async def test_turn_end_carries_status_and_totals(client):
    http, harness = client
    harness.fake_llm.scripts = [tool_call_script("call_1", "echo", {"text": "hi"}), text_script("完成")]
    result = await _run(http, harness)
    turn_end = next(e for e in result["events"] if e["type"] == "turn.end")
    payload = turn_end["payload"]
    assert payload["status"] == "completed"
    assert payload["rounds"] == 2
    assert payload["usage"]["input_tokens"] == 12  # 5 + 7
    assert payload["usage"]["output_tokens"] == 4  # 1 + 3
    assert payload["duration_ms"] >= 0


async def test_messages_carry_turn_id_and_group_by_turn(client):
    http, harness = client
    harness.fake_llm.scripts = [text_script("第一轮"), text_script("第二轮")]
    session = (await http.post("/api/v1/sessions", json={})).json()
    for text in ("问题一", "问题二"):
        await http.post(
            "/api/v1/chat/stream",
            json={
                "session_id": session["id"],
                "items": [
                    {"type": "message", "role": "user", "content": [{"type": "text", "text": text}]}
                ],
            },
        )
    messages = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
    turn_ids = [message["turn_id"] for message in messages if message["role"] == "user"]
    assert len(turn_ids) == 2
    assert turn_ids[0] != turn_ids[1]
    # 每条消息都有 turn_id（工具条目也一样）
    assert all(message["turn_id"] for message in messages)
    # 两轮的用户/助手消息各自成组
    groups: dict[str, int] = {}
    for message in messages:
        groups[message["turn_id"]] = groups.get(message["turn_id"], 0) + 1
    assert len(groups) == 2
    assert all(count >= 2 for count in groups.values())


async def test_turn_context_records_round_and_request(client):
    http, harness = client
    harness.fake_llm.scripts = [text_script("好")]
    result = await _run(http, harness)
    context = next(e for e in result["events"] if e["type"] == "turn.context")
    assert context["payload"]["round"] == 1
    assert context["payload"]["request"] is not None
    request = context["payload"]["request"]
    assert "system_blocks" in request
    assert "tools" in request


async def test_usage_by_turn_aggregates_messages_and_steps(client):
    """用量页数据：每轮 token/费用 + 该轮的 step 数 + 会话总计。"""
    http, harness = client
    harness.fake_llm.scripts = [
        text_script("一", Usage(input_tokens=100, output_tokens=10, cost_usd=0.01)),
        text_script("二", Usage(input_tokens=200, output_tokens=20, cost_usd=0.02)),
    ]
    session = (await http.post("/api/v1/sessions", json={})).json()
    for text in ("问题一", "问题二"):
        await http.post(
            "/api/v1/chat/stream",
            json={
                "session_id": session["id"],
                "items": [
                    {"type": "message", "role": "user", "content": [{"type": "text", "text": text}]}
                ],
            },
        )
    data = (await http.get(f"/api/v1/sessions/{session['id']}/usage/turns")).json()
    assert len(data["items"]) == 2
    first = data["items"][0]
    assert first["input_tokens"] == 100
    assert first["output_tokens"] == 10
    assert first["cost_usd"] == pytest.approx(0.01)
    assert first["steps"] == 1
    # 单次上游调用：上下文占用就等于这一次的 prompt token
    assert first["context_input_tokens"] == 100
    assert data["totals"]["input_tokens"] == 300
    assert data["totals"]["output_tokens"] == 30
    assert data["totals"]["turns"] == 2
    assert data["totals"]["cost_usd"] == pytest.approx(0.03)


async def test_usage_by_turn_context_is_last_call_not_sum(client):
    """上下文占用取最后一次上游调用，而不是这一轮的输入合计。

    回归：工具循环里每圈都把整段历史重发一遍，用合计算「最近一轮上下文 N%」
    会算出远超 100% 的假数字（线上真实案例：一轮 172 圈 → 1200%）。
    """
    http, harness = client
    harness.fake_llm.scripts = [
        tool_call_script("call_1", "echo", {"text": "hi"}),  # 第一圈：5
        text_script("完成", Usage(input_tokens=7, output_tokens=3)),  # 第二圈：7
    ]
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    assert response.status_code == 200, response.text
    data = (await http.get(f"/api/v1/sessions/{session['id']}/usage/turns")).json()
    turn = data["items"][0]
    # 账单口径：两圈相加
    assert turn["input_tokens"] == 12
    assert turn["steps"] == 2
    # 上下文口径：只取最后一圈
    assert turn["context_input_tokens"] == 7


async def test_usage_turn_count_matches_chat_turns(client):
    """用量页的轮数必须和对话里数的轮数一致（都在 `list_turns` 的口径上）。

    回归：在 `ask_user` 上挂起的一轮没有任何助手正文消息，消息上的 `usage_json`
    也就没有；只按消息算用量的实现会把它整轮丢掉，于是「费用计算」会话对话里
    4 轮、用量页只显示 3 轮。
    """
    http, harness = client
    harness.fake_llm.scripts = [tool_call_script("q1", "ask_user", {"question": "选哪个？"})]
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    assert response.status_code == 200, response.text
    turns = (await http.get(f"/api/v1/sessions/{session['id']}/turns")).json()["items"]
    data = (await http.get(f"/api/v1/sessions/{session['id']}/usage/turns")).json()
    assert len(turns) == 1, "挂起的一轮也是一轮"
    assert [item["turn_id"] for item in data["items"]] == [item["turn_id"] for item in turns]
    # 这一轮确实跑过一次上游调用（有 step），不该因为缺消息被过滤成空行
    assert data["items"][0]["steps"] == 1
    assert data["items"][0]["input_tokens"] == 5


async def test_usage_skips_turn_without_messages(client):
    """只有轨迹、一条消息都没落的轮次不进用量：对话里根本看不到它。

    回归：上游卡住/进程中断的轮次会留下 turn.start 与 step.end，但没有消息；
    用量页若按事件数轮，就会多出一行用户认不出的「Turn N」，和对话轮数对不上。
    """
    http, harness = client
    harness.fake_llm.scripts = [text_script("一", Usage(input_tokens=100, output_tokens=10))]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    plugin = harness.kernel.plugins.get("api.v1").instance
    store = plugin.store
    ghost = f"{session['id']}:req_ghost"
    for event_type in ("turn.start", "step.end", "turn.end"):
        store.append_event(
            session_id=session["id"],
            turn_id=ghost,
            seq=None,
            type=event_type,
            payload={"usage": {"input_tokens": 999, "output_tokens": 9}},
        )
    data = (await http.get(f"/api/v1/sessions/{session['id']}/usage/turns")).json()
    assert [item["turn_id"] for item in data["items"]] != [ghost]
    assert len(data["items"]) == 1
    assert data["totals"]["input_tokens"] == 100


async def test_usage_and_turn_index_ignore_state_turn(client):
    """合成轮次 `state` 不算一轮：它是旁路消息（等确认超时的工具输出）的容器。

    回归：`list_turns` 以前把 `state` 也数进去，于是它之后的「第 N 轮」整体跳号，
    用量页还多出一行既没有 token 也没有 step 的 Turn。
    """
    http, harness = client
    harness.fake_llm.scripts = [text_script("一", Usage(input_tokens=100, output_tokens=10))]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    plugin = harness.kernel.plugins.get("api.v1").instance
    # 不传 turn_id 的旁路条目会落到合成轮次 `state`
    plugin.store.add_item(
        session_id=session["id"],
        item_type="function_call_output",
        role="tool",
        content=[{"type": "text", "text": "这次工具调用没有等到确认，已取消。"}],
        meta={"call_id": "call_cancelled", "name": "bash"},
    )
    turns = (await http.get(f"/api/v1/sessions/{session['id']}/turns")).json()["items"]
    data = (await http.get(f"/api/v1/sessions/{session['id']}/usage/turns")).json()
    assert [item["index"] for item in turns] == [1]
    assert [item["turn_id"] for item in data["items"]] == [turns[0]["turn_id"]]
    assert data["totals"]["turns"] == 1


async def test_failed_turn_does_not_double_count_usage(client):
    """失败的一轮：失败标记消息不能再带一份 usage，否则会出现 200% 的假上下文。"""
    http, harness = client
    harness.fake_llm.scripts = [
        [
            StreamEvent(type="start", model="fake-model", provider="fake"),
            StreamEvent(type="text.delta", index=0, text="半句"),
            StreamEvent(type="usage", usage=Usage(input_tokens=90, output_tokens=5)),
            StreamEvent(type="error", code="upstream_error", message="上游炸了", retryable=False),
        ]
    ]
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    assert response.status_code == 200, response.text
    data = (await http.get(f"/api/v1/sessions/{session['id']}/usage/turns")).json()
    assert len(data["items"]) == 1
    turn = data["items"][0]
    # 正文那一条带 usage，失败标记那一条不带：整轮只记一次 90
    assert turn["input_tokens"] == 90
    assert turn["context_input_tokens"] == 90


async def test_repeat_tool_calls_inject_model_reminder(client):
    """连续 3 次相同工具+参数后，下一请求给模型注入提醒（不阻断、不落用户消息）。"""
    http, harness = client
    harness.fake_llm.scripts = [
        tool_call_script("call_1", "echo", {"text": "hi"}),
        tool_call_script("call_2", "echo", {"text": "hi"}),
        tool_call_script("call_3", "echo", {"text": "hi"}),
        text_script("完成"),
    ]
    result = await _run(http, harness)
    assert len(harness.fake_llm.requests) == 4
    last = harness.fake_llm.requests[-1]
    system_texts = [
        part.text
        for item in last.items
        if item.role == "system"
        for part in item.content
        if part.text
    ]
    assert any("工具调用提醒" in text and "连续第 3 次" in text for text in system_texts)
    messages = (
        await http.get(f"/api/v1/sessions/{result['session_id']}/messages?limit=50")
    ).json()["items"]
    assert not any(
        "工具调用提醒" in (part.get("text", "") if isinstance(part, dict) else "")
        for message in messages
        for part in message.get("content", [])
    )


async def test_tool_execution_emits_start_event(client):
    """工具真正执行前发 tool.start，前端可显示活动状态。"""
    http, harness = client
    harness.fake_llm.scripts = [
        tool_call_script("call_1", "echo", {"text": "hi"}),
        text_script("完成"),
    ]
    result = await _run(http, harness)
    types = types_of(result["events"])
    assert "tool.start" in types
    start = next(e for e in result["events"] if e["type"] == "tool.start")
    assert start["payload"]["call_id"] == "call_1"
    assert start["payload"]["name"] == "echo"
    assert start["payload"]["status"] == "running"
    assert types.index("tool.start") < types.index("tool_result")

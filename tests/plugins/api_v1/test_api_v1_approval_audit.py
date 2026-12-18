"""阶段 4：审批审计与 fail-closed（判据 9、10）。

判据 9：审批挂起期间 turn 仍打开；`approval/asked` 与 `approval/decided` 成对。
判据 10：审批结果 fail-closed —— 缺失 / 不负责（跨会话）/ 异常 / 不合规 → `unavailable`。

纪律：红了只能放宽预算、延长等待或修判据，不许改被测对象。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider, PluginHarness
from portico.kernel.tooling import ToolCall
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
TOOL_DIR = REPO_ROOT / "plugins" / "tool_runtime"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TOOL_DIR))

USER_ITEMS = [
    {"type": "message", "role": "user", "content": [{"type": "text", "text": "读文件"}]}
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


def parse_sse(raw: bytes) -> list[dict]:
    frames = []
    for block in raw.decode("utf-8").split("\n\n"):
        data_line = next((ln for ln in block.splitlines() if ln.startswith("data: ")), None)
        if data_line is None:
            continue
        frames.append({"data": json.loads(data_line[len("data: ") :])})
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


# ---------- 判据 9：asked / decided 成对 ----------


async def _wait_for(predicate, timeout: float = 3.0) -> None:
    """等某个日志条件成立（轨迹事件是异步落库的，SSE 返回时可能还没写完）。"""
    import asyncio
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"等待条件超时（{timeout}s）")


def _approval_events(store, session_id: str) -> tuple[list[dict], list[dict]]:
    events = store.log.events(session_id)
    asked = [e for e in events if e["type"] == "approval/asked"]
    decided = [e for e in events if e["type"] == "approval/decided"]
    return asked, decided


async def test_suspend_writes_paired_approval_events(client):
    """挂起时记一条 approval/asked，日志里没有 decided（等人决定）。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    plugin = harness.kernel.plugins.get("api.v1").instance
    asked, decided = _approval_events(plugin.store, session["id"])
    assert len(asked) == 1
    assert asked[0]["payload"]["call_id"] == "c1"
    assert asked[0]["payload"]["name"] == "read_text_file"
    assert decided == [], "还没人决定，不该有 decided"


async def test_decision_writes_paired_approval_events(client, tmp_path):
    """用户批准后补一条 decided，与 asked 成对（同 call_id）。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script("c1", "read_text_file", {"path": "a.md"}),
        {"text": "读完了"},
    ]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    response = await http.post(
        f"/api/v1/sessions/{session['id']}/tool-approvals/c1", json={"decision": "approve"}
    )
    assert response.status_code == 200
    # 触发恢复，让工具真的跑完（approve 只改状态，恢复要再发请求）
    await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session["id"], "items": [], "tool_decisions": {"c1": "approve"}},
    )

    plugin = harness.kernel.plugins.get("api.v1").instance
    asked, decided = _approval_events(plugin.store, session["id"])
    assert len(asked) == 1
    assert len(decided) == 1, "批准后必须有且只有一条 decided"
    assert asked[0]["payload"]["call_id"] == decided[0]["payload"]["call_id"] == "c1"
    assert decided[0]["payload"]["status"] == "approved"


async def test_every_asked_has_exactly_one_decided(client):
    """审计配对不变量：每条 asked 最多一条 decided，且 call_id 能对上。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})
    await http.post(
        f"/api/v1/sessions/{session['id']}/tool-approvals/c1", json={"decision": "deny"}
    )

    plugin = harness.kernel.plugins.get("api.v1").instance
    asked, decided = _approval_events(plugin.store, session["id"])
    asked_ids = [e["payload"]["call_id"] for e in asked]
    decided_ids = [e["payload"]["call_id"] for e in decided]
    assert len(asked_ids) == len(set(asked_ids)), "同一个 call_id 不该有两条 asked"
    assert set(decided_ids) <= set(asked_ids), "decided 必须能对上一条 asked"
    assert len(decided_ids) == len(set(decided_ids)), "同一个 call_id 不该有两条 decided"


async def test_suspend_keeps_turn_open_in_log(client):
    """判据 9：挂起期间日志里有 turn/suspended，且没有收口的 turn/end。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    plugin = harness.kernel.plugins.get("api.v1").instance
    # turn/suspended 由轨迹事件触发、异步落库：等它出现再断言。
    await _wait_for(
        lambda: any(
            e["type"] == "turn/suspended" for e in plugin.store.log.events(session["id"])
        )
    )
    events = plugin.store.log.events(session["id"])
    suspended = [e for e in events if e["type"] == "turn/suspended"]
    assert len(suspended) == 1, "挂起必须在日志里留痕"
    assert suspended[0]["payload"]["reason"] == "awaiting_approval"
    # 审批事件与该轮挂在同一个 turn 上（不是 state 合成轮次）
    asked = [e for e in events if e["type"] == "approval/asked"]
    assert asked[0]["turn_id"] == suspended[0]["turn_id"]


async def test_approval_turn_is_registered_and_cleared(client):
    """挂起期间会话仍记着「这一轮还开着」；结束后清掉。"""
    http, harness = client
    llm = harness.fake_llm
    llm.scripts = [
        tool_call_script("c1", "read_text_file", {"path": "a.md"}),
        {"text": "done"},
    ]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    plugin = harness.kernel.plugins.get("api.v1").instance
    await _wait_for(lambda: session["id"] in plugin._approval_turn)
    assert session["id"] in plugin._approval_turn, "挂起期间必须记着这一轮"

    await http.post(
        f"/api/v1/sessions/{session['id']}/tool-approvals/c1", json={"decision": "approve"}
    )
    await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session["id"], "items": [], "tool_decisions": {"c1": "approve"}},
    )
    assert session["id"] not in plugin._approval_turn, "轮次收口后要清掉归属"


# ---------- 判据 10：fail-closed ----------


@pytest.fixture()
async def runtime(make_harness):
    """只起 tool.runtime，直接测执行侧的审批判定。"""
    harness: PluginHarness = make_harness()
    harness.register_fakes()
    await harness.start()
    await harness.load(TOOL_DIR)
    try:
        from portico.kernel.tooling import TOOL_RUNTIME_CAPABILITY

        yield harness.kernel.capabilities.get(TOOL_RUNTIME_CAPABILITY)
    finally:
        await harness.stop()


def _call(call_id: str = "c1", name: str = "read_text_file") -> ToolCall:
    return ToolCall(call_id=call_id, name=name, arguments={"path": "a.md"})


async def test_approved_call_executes(runtime):
    """正常路径：本会话 approved 记录 → 放行执行。"""
    session_id = "sess_ok"
    approval = runtime._store.create(
        call_id="c1", session_id=session_id, request_id="r1", name="read_text_file", arguments={}
    )
    runtime._store.set_status("c1", status="approved", decision="approve")
    assert approval is not None
    block = runtime._approval_block(_call(), session_id=session_id)
    assert block is None, "已批准就该放行"


async def test_missing_approval_record_is_unavailable(runtime):
    """判据 10：审批记录缺失 → APPROVAL_UNAVAILABLE（不能默认放行）。"""
    block = runtime._approval_block(_call("nope"), session_id="sess_x")
    assert block is not None
    assert block.error.code == "APPROVAL_UNAVAILABLE"
    assert block.status == "denied"


async def test_approval_from_other_session_is_unavailable(runtime):
    """判据 10：审批记录属于别的会话 → 不可用（不负责的审批不算数）。"""
    runtime._store.create(
        call_id="c2", session_id="sess_other", request_id="r1", name="read_text_file", arguments={}
    )
    runtime._store.set_status("c2", status="approved", decision="approve")
    block = runtime._approval_block(_call("c2"), session_id="sess_mine")
    assert block is not None
    assert block.error.code == "APPROVAL_UNAVAILABLE"


async def test_store_exception_is_unavailable(runtime, monkeypatch):
    """判据 10：查询审批抛异常 → 不可用（异常也不能放行）。"""

    def boom(_call_id: str):
        raise RuntimeError("数据库炸了")

    monkeypatch.setattr(runtime._store, "get", boom)
    block = runtime._approval_block(_call("c3"), session_id="sess_e")
    assert block is not None
    assert block.error.code == "APPROVAL_UNAVAILABLE"


async def test_denied_is_rejected_not_unavailable(runtime):
    """用户明确拒绝 → APPROVAL_REJECTED（与「不可用」区分开）。"""
    runtime._store.create(
        call_id="c4", session_id="sess_d", request_id="r1", name="read_text_file", arguments={}
    )
    runtime._store.set_status("c4", status="denied", decision="deny")
    block = runtime._approval_block(_call("c4"), session_id="sess_d")
    assert block is not None
    assert block.error.code == "APPROVAL_REJECTED"


async def test_expired_is_unavailable(runtime):
    """用户没管就作废（expired）→ 不可用，不是「被拒绝」。"""
    runtime._store.create(
        call_id="c5", session_id="sess_x5", request_id="r1", name="read_text_file", arguments={}
    )
    runtime._store.set_status("c5", status="expired", decision=None)
    block = runtime._approval_block(_call("c5"), session_id="sess_x5")
    assert block is not None
    assert block.error.code == "APPROVAL_UNAVAILABLE"


async def test_malformed_decision_is_unavailable(runtime, monkeypatch):
    """判据 10：状态说 approved、决定值却不合规 → 不可用。

    注意构造方式：库里写 `decision='maybe'` 会被 pydantic 直接拒掉（`ToolApproval`
    的字段是 `ApprovalDecision | None`），异常会被异常分支接住——那样测到的是
    「查询异常」而不是这条判据。所以这里用 `model_construct` 绕过校验，模拟一条
    **已经混进来**的坏记录，专门验证判定逻辑自己会拦。
    """
    from portico.kernel.tooling import ToolApproval

    bad = ToolApproval.model_construct(
        call_id="c6",
        session_id="sess_bad",
        request_id="r1",
        name="read_text_file",
        arguments={},
        status="approved",
        decision="maybe",  # 绕过 Literal 校验的坏值
        created_at="2026-12-17T00:00:00Z",
        decided_at="2026-12-17T00:00:01Z",
    )
    monkeypatch.setattr(runtime._store, "get", lambda _call_id: bad)
    block = runtime._approval_block(_call("c6"), session_id="sess_bad")
    assert block is not None
    assert block.error.code == "APPROVAL_UNAVAILABLE"


async def test_unknown_status_is_unavailable(runtime):
    """判据 10：状态不明（例如 pending 串到执行侧）→ 不可用。"""
    runtime._store.create(
        call_id="c7", session_id="sess_p", request_id="r1", name="read_text_file", arguments={}
    )
    block = runtime._approval_block(_call("c7"), session_id="sess_p")
    assert block is not None
    assert block.error.code == "APPROVAL_UNAVAILABLE"


async def test_unapproved_tool_still_executes(runtime):
    """没有走审批的工具不受 fail-closed 影响（查不到记录是正常状态）。

    fail-closed 只对「被判过审批」的调用生效；`approval_required=False` 且没有
    审批记录的普通调用必须照常执行，否则会把所有工具都拦死。
    """
    outcome = await runtime.execute(
        _call("plain", "now").model_copy(update={"arguments": {}}),
        session_id="sess_plain",
        context={"approval_required": False},
    )
    assert outcome.status == "ok", f"未走审批的工具不该被拦：{outcome.error}"


async def test_required_but_missing_approval_is_blocked_at_execute(runtime):
    """同一次调用，一旦标记为「需要审批」且没有记录，执行侧就必须拦下。"""
    outcome = await runtime.execute(
        _call("gated", "now"), session_id="sess_gated", context={"approval_required": True}
    )
    assert outcome.status == "denied"
    assert outcome.error is not None and outcome.error.code == "APPROVAL_UNAVAILABLE"

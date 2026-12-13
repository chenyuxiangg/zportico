"""契约测试：工具运行时与审批门（`plugins/tool_runtime` + 管线集成）。

分两层：

- 插件层（`tool.runtime`）：注册表、判定、参数校验、执行、审批记录；
- 管线层：模型要调工具 → 网关执行 → 结果回灌 → 模型接着想；需要审批时挂起，
  批准后的恢复请求**不重新调首轮模型**。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from helpers import MODELS_YAML, collect, make_rc, make_request

from portico.kernel.errors import Conflict, NotFound
from portico.kernel.harness import FakeLLMProvider, PluginHarness
from portico.kernel.plugins import PluginState
from portico.kernel.tooling import ToolCall, ToolSpec
from portico.kernel.types import ContentPart, Item, StreamEvent, ToolDef, Usage

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "tool_runtime"


class ScriptedLLM(FakeLLMProvider):
    """每轮上游调用给一段不同的脚本（工具循环要跑好几轮）。"""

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


def _tool_call_events(call_id: str, name: str, arguments: dict[str, Any]) -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="tool_call.delta", call_id=call_id, name=name, text="{}"),
        StreamEvent(
            type="tool_call.done",
            call_id=call_id,
            name=name,
            arguments=arguments,
            raw={"requires_approval": False},
        ),
        StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1)),
        StreamEvent(type="end", finish_reason="tool_calls"),
    ]


def _text_events(text: str) -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text=text),
        StreamEvent(type="usage", usage=Usage(input_tokens=7, output_tokens=3)),
        StreamEvent(type="end", finish_reason="stop"),
    ]


async def _boot(
    tmp_path: Path,
    *,
    config: dict[str, Any] | None = None,
    agent: dict[str, Any] | None = None,
) -> tuple[PluginHarness, Any]:
    models_path = tmp_path / "models.yaml"
    models_path.write_text(MODELS_YAML, encoding="utf-8")
    harness = PluginHarness(root=tmp_path)
    harness.kernel.config.models_file = models_path
    if agent:
        for key, value in agent.items():
            setattr(harness.kernel.config.agent, key, value)
    harness.fake_llm = ScriptedLLM()
    await harness.start()
    record = await harness.load(PLUGIN_DIR, config=config or None)
    assert record.state is PluginState.ACTIVE, record.error
    runtime = harness.kernel.capabilities.get("tool_runtime")
    assert runtime is not None
    return harness, runtime


@pytest.fixture
async def runtime(tmp_path: Path):
    harness, rt = await _boot(tmp_path)
    try:
        yield rt
    finally:
        await harness.stop()


# ---------- 注册表 ----------


async def test_builtin_tools_are_registered(runtime):
    names = [spec.name for spec in runtime.list_tools()]
    assert names == ["echo", "now", "read_text_file"]
    gated = runtime.resolve("read_text_file")
    assert gated is not None and gated.requires_approval is True
    assert runtime.resolve("echo").requires_approval is False  # type: ignore[union-attr]


async def test_disabled_builtin_tools_are_not_registered(tmp_path):
    harness, rt = await _boot(tmp_path, config={"enabled_builtin": ["now"]})
    try:
        assert [s.name for s in rt.list_tools()] == ["now"]
    finally:
        await harness.stop()


# ---------- 判定 ----------


async def test_unregistered_tool_is_passthrough(runtime):
    decision = await runtime.decide(ToolCall(call_id="c1", name="nope"), session_id="s1")
    assert decision.action == "passthrough"
    assert runtime.list_approvals(session_id="s1") == []


async def test_tool_without_approval_executes_immediately(runtime):
    decision = await runtime.decide(ToolCall(call_id="c1", name="echo"), session_id="s1")
    assert decision.action == "execute"


async def test_gated_tool_suspends_and_records_pending(runtime):
    call = ToolCall(call_id="c1", name="read_text_file", arguments={"path": "a.md"})
    decision = await runtime.decide(call, session_id="s1", request_id="req_1")
    assert decision.action == "suspend"
    pending = runtime.list_approvals(session_id="s1", status="pending")
    assert [a.call_id for a in pending] == ["c1"]
    assert pending[0].arguments == {"path": "a.md"}
    assert pending[0].request_id == "req_1"


async def test_repeated_decide_does_not_duplicate_the_record(runtime):
    call = ToolCall(call_id="c1", name="read_text_file", arguments={"path": "a.md"})
    await runtime.decide(call, session_id="s1")
    await runtime.decide(call, session_id="s1")
    assert len(runtime.list_approvals(session_id="s1")) == 1


async def test_requested_approval_forces_the_gate(runtime):
    """客户端在请求里把工具标成 requires_approval，网关要照办。"""
    decision = await runtime.decide(
        ToolCall(call_id="c1", name="echo"), session_id="s1", requested_approval=True
    )
    assert decision.action == "suspend"


async def test_approval_mode_never_skips_the_gate(tmp_path):
    harness, rt = await _boot(tmp_path, agent={"approval_mode": "never"})
    try:
        decision = await rt.decide(ToolCall(call_id="c1", name="read_text_file"), session_id="s1")
        assert decision.action == "execute"
    finally:
        await harness.stop()


async def test_approval_mode_always_gates_everything(tmp_path):
    harness, rt = await _boot(tmp_path, agent={"approval_mode": "always"})
    try:
        decision = await rt.decide(ToolCall(call_id="c1", name="echo"), session_id="s1")
        assert decision.action == "suspend"
    finally:
        await harness.stop()


async def test_approval_mode_partition_only_allows_listed(tmp_path):
    """partition：白名单内直接放行，白名单外一律问。"""
    harness, rt = await _boot(
        tmp_path, agent={"approval_mode": "partition", "auto_approve": ["echo"]}
    )
    try:
        allowed = await rt.decide(ToolCall(call_id="c1", name="echo"), session_id="s1")
        assert allowed.action == "execute"
        gated = await rt.decide(ToolCall(call_id="c2", name="read_text_file"), session_id="s1")
        assert gated.action == "suspend"
    finally:
        await harness.stop()


async def test_approval_mode_partition_supports_glob(tmp_path):
    harness, rt = await _boot(
        tmp_path, agent={"approval_mode": "partition", "auto_approve": ["read_*"]}
    )
    try:
        allowed = await rt.decide(ToolCall(call_id="c1", name="read_text_file"), session_id="s1")
        assert allowed.action == "execute"
        gated = await rt.decide(ToolCall(call_id="c2", name="echo"), session_id="s1")
        assert gated.action == "suspend"
    finally:
        await harness.stop()


async def test_approval_mode_manual_is_default_alias(tmp_path):
    harness, rt = await _boot(tmp_path, agent={"approval_mode": "manual"})
    try:
        assert (await rt.decide(ToolCall(call_id="c1", name="echo"), session_id="s1")).action == "execute"
        assert (
            await rt.decide(ToolCall(call_id="c2", name="read_text_file"), session_id="s1")
        ).action == "suspend"
    finally:
        await harness.stop()


async def test_approval_mode_reads_agent_config_at_call_time(tmp_path):
    """设置页切换审批模式后立即生效：判定时读当前 agent 段，不用重启/重载插件。"""
    harness, rt = await _boot(tmp_path, agent={"approval_mode": "manual"})
    try:
        gated = await rt.decide(ToolCall(call_id="c1", name="read_text_file"), session_id="s1")
        assert gated.action == "suspend"

        # 模拟 PUT /settings/agent：apply_settings 会整体替换 kernel.config.agent
        harness.kernel.config.agent = harness.kernel.config.agent.model_copy(
            update={"approval_mode": "auto"}
        )
        allowed = await rt.decide(ToolCall(call_id="c2", name="read_text_file"), session_id="s1")
        assert allowed.action == "execute"

        # partition 的白名单同样现读
        harness.kernel.config.agent = harness.kernel.config.agent.model_copy(
            update={"approval_mode": "partition", "auto_approve": ["read_*"]}
        )
        assert (
            await rt.decide(ToolCall(call_id="c3", name="read_text_file"), session_id="s1")
        ).action == "execute"
        assert (
            await rt.decide(ToolCall(call_id="c4", name="echo"), session_id="s1")
        ).action == "suspend"
    finally:
        await harness.stop()


# ---------- 审批面 ----------


async def test_approve_then_decide_executes(runtime):
    call = ToolCall(call_id="c1", name="read_text_file", arguments={"path": "a.md"})
    await runtime.decide(call, session_id="s1")
    approval = runtime.decide_approval("c1", session_id="s1", decision="approve")
    assert approval.status == "approved"
    assert (await runtime.decide(call, session_id="s1")).action == "execute"


async def test_always_grants_the_whole_session(runtime):
    await runtime.decide(ToolCall(call_id="c1", name="read_text_file"), session_id="s1")
    runtime.decide_approval("c1", session_id="s1", decision="always")
    # 换了 call_id 也不再问
    later = await runtime.decide(ToolCall(call_id="c2", name="read_text_file"), session_id="s1")
    assert later.action == "execute"
    # 别的会话不受影响
    other = await runtime.decide(ToolCall(call_id="c3", name="read_text_file"), session_id="s2")
    assert other.action == "suspend"


async def test_deny_produces_a_denied_outcome(runtime):
    call = ToolCall(call_id="c1", name="read_text_file", arguments={"path": "a.md"})
    await runtime.decide(call, session_id="s1")
    runtime.decide_approval("c1", session_id="s1", decision="deny")
    outcome = await runtime.execute(call, session_id="s1")
    assert outcome.status == "denied"
    assert "拒绝" in outcome.output


async def test_deciding_twice_conflicts(runtime):
    await runtime.decide(ToolCall(call_id="c1", name="read_text_file"), session_id="s1")
    runtime.decide_approval("c1", session_id="s1", decision="approve")
    with pytest.raises(Conflict):
        runtime.decide_approval("c1", session_id="s1", decision="deny")


async def test_deciding_unknown_call_is_not_found(runtime):
    with pytest.raises(NotFound):
        runtime.decide_approval("ghost", session_id="s1", decision="approve")


async def test_another_session_cannot_decide(runtime):
    await runtime.decide(ToolCall(call_id="c1", name="read_text_file"), session_id="s1")
    with pytest.raises(NotFound):
        runtime.decide_approval("c1", session_id="s2", decision="approve")


async def test_pending_approvals_never_expire(runtime):
    """审批不设过期时间：挂起多久都还在等确认，随时可以批。"""
    call = ToolCall(call_id="c1", name="read_text_file", arguments={"path": "a.md"})
    await runtime.decide(call, session_id="s1")
    # 把这条记录的时间戳改成很久以前：按时间过期的实现会在这里把它收走
    runtime._store._conn.execute(  # noqa: SLF001 - 判定要能钉住
        "UPDATE tool_approvals SET created_at = '2000-01-01T00:00:00+00:00' WHERE call_id = 'c1'"
    )
    runtime._store._conn.commit()  # noqa: SLF001

    pending = runtime.list_approvals(session_id="s1", status="pending")
    assert [approval.call_id for approval in pending] == ["c1"]

    approval = runtime.decide_approval("c1", session_id="s1", decision="approve")
    assert approval.status == "approved"
    outcome = await runtime.execute(call, session_id="s1")
    assert outcome.status != "denied"


async def test_dangling_approval_is_closed_when_a_new_message_arrives(runtime):
    """用户没管审批就发新消息：悬空的调用必须收口，之后不能再批。"""
    call = ToolCall(call_id="c1", name="read_text_file", arguments={"path": "a.md"})
    await runtime.decide(call, session_id="s1")
    runtime.close_approval("c1", session_id="s1")

    assert runtime.list_approvals(session_id="s1", status="pending") == []
    outcome = await runtime.execute(call, session_id="s1")
    assert outcome.status == "denied"
    assert "超时" not in outcome.output
    with pytest.raises(Conflict):
        runtime.decide_approval("c1", session_id="s1", decision="approve")


# ---------- 执行 ----------


async def test_execute_returns_rendered_output(runtime):
    outcome = await runtime.execute(ToolCall(call_id="c1", name="echo", arguments={"text": "hi"}), session_id="s1")
    assert outcome.status == "ok"
    assert '"text": "hi"' in outcome.output


async def test_invalid_arguments_come_back_as_a_result_not_an_exception(runtime):
    outcome = await runtime.execute(ToolCall(call_id="c1", name="echo", arguments={}), session_id="s1")
    assert outcome.status == "invalid"
    assert "text 是必填项" in outcome.output


async def test_unknown_arguments_are_rejected(runtime):
    outcome = await runtime.execute(
        ToolCall(call_id="c1", name="echo", arguments={"text": "hi", "nope": 1}), session_id="s1"
    )
    assert outcome.status == "invalid"
    assert "不是允许的参数" in outcome.output


async def test_unregistered_tool_execution_reports_an_error(runtime):
    outcome = await runtime.execute(ToolCall(call_id="c1", name="ghost"), session_id="s1")
    assert outcome.status == "error"
    assert "未在网关注册" in outcome.output


async def test_provider_failure_becomes_an_error_result(runtime, tmp_path):
    (tmp_path / "data" / "workspace").mkdir(parents=True, exist_ok=True)
    outcome = await runtime.execute(
        ToolCall(call_id="c1", name="read_text_file", arguments={"path": "missing.md"}), session_id="s1"
    )
    assert outcome.status == "error"
    assert "missing.md" in outcome.output


async def test_execution_timeout_is_reported(runtime):
    spec = runtime.resolve("now")
    assert spec is not None
    spec.timeout_s = 0.01

    class Slow:
        plugin_id = "tool.runtime"

        def tools(self) -> list[ToolSpec]:
            return [ToolSpec(name="slow", provider="tool.runtime", timeout_s=0.01)]

        async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
            del name, arguments, context
            import asyncio

            await asyncio.sleep(5)
            return "never"

    runtime._caps.provide("tool_provider", Slow(), priority=100)  # noqa: SLF001
    outcome = await runtime.execute(ToolCall(call_id="c1", name="slow"), session_id="s1")
    assert outcome.status == "timeout"


# ---------- 管线集成 ----------


async def test_pipeline_executes_tool_and_feeds_result_back(tmp_path):
    harness, _ = await _boot(tmp_path)
    try:
        llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
        llm.scripts = [
            _tool_call_events("c1", "echo", {"text": "hi"}),
            _text_events("已回显 hi"),
        ]
        completed: list[dict] = []
        harness.kernel.events.subscribe("llm.completed", lambda name, payload: completed.append(payload))

        req = make_request(conversation_id="s1", tools=[ToolDef(name="echo")])
        events = await collect(harness.kernel.stream_chat(req, make_rc()))
        await harness.kernel.drain()

        types = [ev.type for ev in events]
        assert types.count("tool_result") == 1
        assert types[-1] == "end"
        result = next(ev for ev in events if ev.type == "tool_result")
        assert result.call_id == "c1" and result.status == "ok"
        assert "hi" in str(result.output)

        # 第二轮模型看到的请求里必须带着工具调用与结果
        assert llm.rounds == 2
        second = llm.requests[1]
        assert [i.type for i in second.items][-2:] == ["function_call", "function_call_output"]

        # 本 turn 产出的条目按发生顺序：调用 → 结果 → 第二轮正文
        produced = [i.type for i in _items_of(completed[0])]
        assert produced == ["function_call", "function_call_output", "message"]
        assert completed[0]["usage"]["input_tokens"] == 12  # 两轮用量相加
    finally:
        await harness.stop()


async def test_pipeline_suspends_on_gated_tool_and_stops(tmp_path):
    harness, rt = await _boot(tmp_path)
    try:
        llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
        llm.scripts = [_tool_call_events("c1", "read_text_file", {"path": "a.md"})]
        seen: list[dict] = []
        harness.kernel.events.subscribe("tool.approval_required", lambda name, payload: seen.append(payload))
        completed: list[dict] = []
        harness.kernel.events.subscribe("llm.completed", lambda name, payload: completed.append(payload))

        events = await collect(harness.kernel.stream_chat(make_request(conversation_id="s1"), make_rc()))
        await harness.kernel.drain()

        assert [ev.type for ev in events].count("tool.approval_required") == 1
        assert not any(ev.type == "tool_result" for ev in events)
        assert llm.rounds == 1  # 挂起就不再往下调模型
        assert seen[0]["call_id"] == "c1"
        assert [a.call_id for a in rt.list_approvals(session_id="s1", status="pending")] == ["c1"]
        assert completed[0]["finish_reason"] == "tool_calls"
        assert [i.type for i in _items_of(completed[0])] == ["function_call"]
    finally:
        await harness.stop()


async def test_delegated_child_denies_gated_tool_without_suspending(tmp_path):
    """子 Agent（请求带 node_id）没有人工确认入口：需审批的工具直接拒绝并继续。"""
    harness, rt = await _boot(tmp_path)
    try:
        llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
        llm.scripts = [
            _tool_call_events("c1", "read_text_file", {"path": "a.md"}),
            _text_events("权限不足，已说明"),
        ]
        events = await collect(
            harness.kernel.stream_chat(
                make_request(conversation_id="s1", metadata={"node_id": "n1"}), make_rc()
            )
        )
        await harness.kernel.drain()

        types = [ev.type for ev in events]
        assert "tool.approval_required" not in types
        result = next(ev for ev in events if ev.type == "tool_result" and ev.call_id == "c1")
        assert result.status == "denied"
        assert "子 Agent 的权限范围" in str(result.output)
        # 审批记录收口为 denied，不残留 pending
        assert rt.list_approvals(session_id="s1", status="pending") == []
        assert llm.rounds == 2  # 拿到拒绝结果后继续调模型
    finally:
        await harness.stop()


async def test_resume_runs_the_tool_without_calling_the_model_first(tmp_path):
    harness, rt = await _boot(tmp_path)
    try:
        llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
        llm.scripts = [_tool_call_events("c1", "read_text_file", {"path": "a.md"})]
        await collect(harness.kernel.stream_chat(make_request(conversation_id="s1"), make_rc()))
        rt.decide_approval("c1", session_id="s1", decision="approve")

        (tmp_path / "data" / "workspace").mkdir(parents=True, exist_ok=True)
        (tmp_path / "data" / "workspace" / "a.md").write_text("内容", encoding="utf-8")

        llm.scripts = [_text_events("读到了")]
        llm.rounds = 0
        llm.requests.clear()
        # 恢复请求：历史末尾是那条没结果的调用
        resume = make_request(
            id="req_2",
            conversation_id="s1",
            metadata={"tool_resume": True},
            items=[Item(type="function_call", call_id="c1", name="read_text_file", arguments={"path": "a.md"})],
        )
        events = await collect(harness.kernel.stream_chat(resume, make_rc(request_id="req_2")))

        assert llm.rounds == 1  # 只调了一次模型：首轮被跳过
        assert [ev.type for ev in events].count("tool_result") == 1
        assert llm.requests[0].items[-1].type == "function_call_output"
        assert "内容" in llm.requests[0].items[-1].text()
    finally:
        await harness.stop()


async def test_resume_with_denial_still_answers_the_model(tmp_path):
    harness, rt = await _boot(tmp_path)
    try:
        llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
        llm.scripts = [_tool_call_events("c1", "read_text_file", {"path": "a.md"})]
        await collect(harness.kernel.stream_chat(make_request(conversation_id="s1"), make_rc()))
        rt.decide_approval("c1", session_id="s1", decision="deny")

        llm.scripts = [_text_events("好的，不读")]
        llm.rounds = 0
        llm.requests.clear()
        resume = make_request(
            id="req_2",
            conversation_id="s1",
            metadata={"tool_resume": True},
            items=[Item(type="function_call", call_id="c1", name="read_text_file", arguments={"path": "a.md"})],
        )
        events = await collect(harness.kernel.stream_chat(resume, make_rc(request_id="req_2")))

        result = next(ev for ev in events if ev.type == "tool_result")
        assert result.status == "denied"
        # 悬空的调用必须配上结果，否则厂商会直接 400
        assert llm.requests[0].items[-1].type == "function_call_output"
    finally:
        await harness.stop()


async def test_resume_without_decision_suspends_again(tmp_path):
    harness, _ = await _boot(tmp_path)
    try:
        llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
        llm.scripts = [_tool_call_events("c1", "read_text_file", {"path": "a.md"})]
        await collect(harness.kernel.stream_chat(make_request(conversation_id="s1"), make_rc()))

        llm.scripts = [_text_events("不该走到这里")]
        llm.rounds = 0
        llm.requests.clear()
        resume = make_request(
            id="req_2",
            conversation_id="s1",
            metadata={"tool_resume": True},
            items=[Item(type="function_call", call_id="c1", name="read_text_file", arguments={"path": "a.md"})],
        )
        events = await collect(harness.kernel.stream_chat(resume, make_rc(request_id="req_2")))

        assert llm.rounds == 0
        assert [ev.type for ev in events] == ["tool.approval_required"]
    finally:
        await harness.stop()


async def test_unregistered_tool_is_only_forwarded(tmp_path):
    """网关不接管没注册的工具：行为与 H-3 之前一致，客户端自己执行。"""
    harness, _ = await _boot(tmp_path)
    try:
        llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
        llm.scripts = [_tool_call_events("c1", "client_side_tool", {})]
        events = await collect(harness.kernel.stream_chat(make_request(conversation_id="s1"), make_rc()))
        assert any(ev.type == "tool_call.done" for ev in events)
        assert not any(ev.type in ("tool_result", "tool.approval_required") for ev in events)
        assert llm.rounds == 1
    finally:
        await harness.stop()


async def test_tool_loop_stops_at_max_rounds(tmp_path):
    harness, _ = await _boot(tmp_path, config={"max_rounds": 2})
    # 管线以 agent.max_rounds 为准（tool.runtime 的配置只是没配时的回退）
    harness.kernel.config.agent.max_rounds = 2
    try:
        llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
        llm.scripts = [_tool_call_events("c1", "echo", {"text": "hi"})]
        exhausted: list[dict] = []
        completed: list[dict] = []
        harness.kernel.events.subscribe("tool.loop_exhausted", lambda name, payload: exhausted.append(payload))
        harness.kernel.events.subscribe("llm.completed", lambda name, payload: completed.append(payload))

        events = await collect(harness.kernel.stream_chat(make_request(conversation_id="s1"), make_rc()))
        await harness.kernel.drain()

        assert llm.rounds == 2
        assert exhausted and exhausted[0]["rounds"] == 2
        # 第二轮的调用没执行，但必须收口：历史里不能留下悬空的 tool_calls
        assert [ev.type for ev in events].count("tool_result") == 1
        produced = [i.type for i in _items_of(completed[0])]
        assert produced == [
            "function_call",
            "function_call_output",
            "function_call",
            "function_call_output",
        ]
        assert _items_of(completed[0])[-1].vendor["status"] == "denied"
    finally:
        await harness.stop()


async def test_mixed_registered_and_unregistered_calls_are_not_executed(tmp_path):
    """一轮里混着没注册的工具时，整轮都归客户端：网关一个都不执行。"""
    harness, _ = await _boot(tmp_path)
    try:
        llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
        llm.scripts = [
            [
                StreamEvent(type="start", model="fake-model", provider="fake"),
                StreamEvent(type="tool_call.done", call_id="c1", name="echo", arguments={"text": "hi"}),
                StreamEvent(type="tool_call.done", call_id="c2", name="client_side", arguments={}),
                StreamEvent(type="end", finish_reason="tool_calls"),
            ]
        ]
        completed: list[dict] = []
        harness.kernel.events.subscribe("llm.completed", lambda name, payload: completed.append(payload))

        events = await collect(harness.kernel.stream_chat(make_request(conversation_id="s1"), make_rc()))
        await harness.kernel.drain()

        assert not any(ev.type in ("tool_result", "tool.approval_required") for ev in events)
        assert llm.rounds == 1
        # 没配对的调用不落进会话条目，客户端自己执行、自己回填
        assert [i.type for i in _items_of(completed[0])] == []
    finally:
        await harness.stop()


async def test_passthrough_and_gated_calls_in_one_round_all_suspend(tmp_path):
    """一批里只要有一个要审批，整批都不执行——不能让模型看到一半结果。"""
    harness, rt = await _boot(tmp_path)
    try:
        llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
        llm.scripts = [
            [
                StreamEvent(type="start", model="fake-model", provider="fake"),
                StreamEvent(type="tool_call.done", call_id="c1", name="echo", arguments={"text": "hi"}),
                StreamEvent(
                    type="tool_call.done", call_id="c2", name="read_text_file", arguments={"path": "a.md"}
                ),
                StreamEvent(type="end", finish_reason="tool_calls"),
            ]
        ]
        events = await collect(harness.kernel.stream_chat(make_request(conversation_id="s1"), make_rc()))
        assert [ev.type for ev in events].count("tool.approval_required") == 1
        assert not any(ev.type == "tool_result" for ev in events)
        assert len(rt.list_approvals(session_id="s1", status="pending")) == 1
        assert llm.rounds == 1
    finally:
        await harness.stop()


def _items_of(payload: dict) -> list[Item]:
    return [Item(**raw) for raw in payload.get("items") or []]


def test_readme_shape_is_stable():
    """内置工具的参数 schema 要能被自己的校验器接受（自洽）。"""
    from portico.kernel.tooling import unsupported_keywords, validate_arguments

    spec = ToolSpec(
        name="x",
        parameters={
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "required": ["a"],
            "additionalProperties": False,
        },
    )
    assert unsupported_keywords(spec.parameters) == []
    assert validate_arguments(spec.parameters, {"a": "1"}) == []
    assert ContentPart(type="text", text="x").type == "text"


async def test_grant_closes_other_pending_approvals(runtime):
    """选“本会话始终允许”后，已挂起的同类调用要同步关闭，不能永远 pending。"""
    c1 = ToolCall(call_id="c1", name="read_text_file", arguments={"path": "a.md"})
    c2 = ToolCall(call_id="c2", name="read_text_file", arguments={"path": "b.md"})
    assert (await runtime.decide(c1, session_id="s1")).action == "suspend"
    assert (await runtime.decide(c2, session_id="s1")).action == "suspend"
    runtime.decide_approval("c1", session_id="s1", decision="always")
    decision = await runtime.decide(c2, session_id="s1")
    assert decision.action == "execute"
    approval = runtime.list_approvals(session_id="s1", status="approved")
    assert {item.call_id for item in approval} >= {"c1", "c2"}

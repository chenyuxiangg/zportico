"""单轮「无进展」熔断：跑得久没关系，原地空转要收口。

线上真实案例 `sess_a5cb4b6ad9974fd9`「新需求」：一个 turn 跑了 716 轮模型调用、
34.6M 输入 token、0 条可见输出、0 行代码改动——全是 grep / git log / curl 反复取证。
DSH 核心不设单轮预算（`dsh-agent-loop` 的 Known Limitations 明确把失控轮次交给
`agent/turn-stopping` 策略），这里补的就是那条策略：

- 连续 N 轮没有正文、没有文件改动、没有 todo/goal 更新 → 先注入一次催办；
- 催办后仍空转，连续 M 轮无进展 → 以 `finish_reason=no-progress` 收口，
  给用户一份账单，并把本会话 goal 置 blocked(code=no-progress)。
"""

from __future__ import annotations

from typing import Any

from helpers import collect, make_rc, make_request

from portico.kernel.harness import FakeLLMProvider
from portico.kernel.tooling import TOOL_RUNTIME_CAPABILITY, ToolDecision, ToolOutcome
from portico.kernel.types import StreamEvent, Usage


class _ToolOnlyLLM(FakeLLMProvider):
    """每一轮只发一个工具调用、不写正文；`stop_after` 轮之后改为正常收尾。"""

    def __init__(self, *, stop_after: int | None = None) -> None:
        super().__init__()
        self.rounds = 0
        self.stop_after = stop_after

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        self.rounds += 1
        if self.stop_after is not None and self.rounds > self.stop_after:
            yield StreamEvent(type="start", model="fake-model", provider="fake")
            yield StreamEvent(type="text.delta", index=0, text="结论。")
            yield StreamEvent(type="end", finish_reason="stop")
            return
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(
            type="tool_call.done",
            call_id=f"call_{self.rounds}",
            name="echo",
            arguments={"text": "再查一遍"},
        )
        yield StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1))
        yield StreamEvent(type="end", finish_reason="tool_calls")


class _ReadOnlyRuntime:
    """只读运行时：调用成功但一行文件都没改。"""

    async def decide(self, call, *, session_id=None, request_id=None, requested_approval=False):
        return ToolDecision(action="execute")

    async def execute(self, call, *, session_id=None, request_id=None, context=None):  # type: ignore[override]
        return ToolOutcome(call_id=call.call_id, name=call.name, status="ok", output="ok", meta={})


class _StallState:
    """最小 agent_state：只记熔断时的 block 调用。"""

    def __init__(self) -> None:
        self.blocked: list[tuple[str, str]] = []

    def block_for_stall(self, session_id: str, *, reason: str) -> None:
        self.blocked.append((session_id, reason))


def _system_texts(request: Any) -> list[str]:
    return [
        "".join(part.text or "" for part in item.content)
        for item in request.items
        if item.type == "message" and item.role == "system"
    ]


async def test_no_progress_nudges_once_then_stops_with_a_report(harness):
    """第 2 轮催办一次、第 4 轮收口；账单可见，goal 置 blocked，不再续轮。"""
    harness.kernel.config.agent.no_progress_nudge_rounds = 2
    harness.kernel.config.agent.no_progress_stop_rounds = 4
    llm = _ToolOnlyLLM()
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    harness.provide(TOOL_RUNTIME_CAPABILITY, _ReadOnlyRuntime(), plugin_id="test.runtime")
    state = _StallState()
    harness.provide("agent_state", state, plugin_id="test.state")

    events = await collect(
        harness.kernel.stream_chat(make_request(conversation_id="c1"), make_rc())
    )

    # 收口：最后一帧是 end(no-progress)，正文明说停了。
    assert events[-1].type == "end" and events[-1].finish_reason == "no-progress"
    report = "".join(ev.text or "" for ev in events if ev.type == "text.delta")
    assert "没有进展" in report and "熔断" in report

    # 第 2 轮注入过催办，之后没有重复催；第 4 轮才停。
    assert llm.rounds == 4
    nudged_requests = [
        request
        for request in llm.requests
        if any("无进展提醒" in text for text in _system_texts(request))
    ]
    # 催办是追加进历史的：第 3、4 轮的请求里都会带上同一条（只有一条）。
    assert len(nudged_requests) == 2
    shown = [
        text
        for request in nudged_requests
        for text in _system_texts(request)
        if "无进展提醒" in text
    ]
    assert len(set(shown)) == 1

    # goal 被置 blocked（带具体原因），api.v1 之后不会再排 goal round。
    assert state.blocked and state.blocked[0][0] == "c1"
    assert "没有正文" in state.blocked[0][1]


async def test_no_progress_guard_can_be_disabled(harness):
    """两个阈值都设 0 时完全关闭：同样的空转只是正常跑完，不注入催办。"""
    harness.kernel.config.agent.no_progress_nudge_rounds = 0
    harness.kernel.config.agent.no_progress_stop_rounds = 0
    llm = _ToolOnlyLLM(stop_after=6)
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    harness.provide(TOOL_RUNTIME_CAPABILITY, _ReadOnlyRuntime(), plugin_id="test.runtime")
    state = _StallState()
    harness.provide("agent_state", state, plugin_id="test.state")

    events = await collect(
        harness.kernel.stream_chat(make_request(conversation_id="c1"), make_rc())
    )

    assert events[-1].type == "end" and events[-1].finish_reason == "stop"
    assert llm.rounds == 7  # 6 轮工具 + 1 轮正文
    assert state.blocked == []
    assert not [
        text
        for request in llm.requests
        for text in _system_texts(request)
        if "无进展提醒" in text
    ]

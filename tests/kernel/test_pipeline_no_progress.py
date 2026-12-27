"""单轮提醒：打转 / 压缩抖动 / 只读长跑——只提醒，绝不收口。

判据不是「有没有写正文、改文件」那种一刀切：在一堆没读过的文件里取证也算进展
（线上 `sess_a6156a5ecc34474e`：40 轮、每一轮都在读没读过的文件，被旧熔断误收口）。
现在的分工是：

- 这里只负责**提醒**（对齐 DSH：DSH 核心不判进展，`dsh-repeat-tool-reminder` 只提醒）；
- 停不停由两条明确的线决定：单轮预算（`max_turn_input_tokens` / `max_turn_cost`）
  与用户手动停止；提醒本身不再有 `stop`。
"""

from __future__ import annotations

from typing import Any

from helpers import collect, make_rc, make_request

from portico.kernel.compaction import CompactionResult
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.tooling import TOOL_RUNTIME_CAPABILITY, ToolDecision, ToolOutcome
from portico.kernel.types import StreamEvent, Usage


class _ScriptedLLM(FakeLLMProvider):
    """按脚本逐轮发一个工具调用；脚本用完后正常收尾（给正文就结束）。"""

    def __init__(self, calls: list[dict[str, Any]]) -> None:
        super().__init__()
        self.calls = calls
        self.rounds = 0

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        self.rounds += 1
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        if self.rounds > len(self.calls):
            yield StreamEvent(type="text.delta", index=0, text="结论。")
            yield StreamEvent(type="end", finish_reason="stop")
            return
        spec = self.calls[self.rounds - 1]
        yield StreamEvent(
            type="tool_call.done",
            call_id=f"call_{self.rounds}",
            name=spec["name"],
            arguments=spec["arguments"],
        )
        yield StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1))
        yield StreamEvent(type="end", finish_reason="tool_calls")


class _ReadOnlyRuntime:
    """只读运行时：调用成功但一行文件都没改。"""

    async def decide(self, call, *, session_id=None, request_id=None, requested_approval=False):
        return ToolDecision(action="execute")

    async def execute(self, call, *, session_id=None, request_id=None, context=None):  # type: ignore[override]
        return ToolOutcome(call_id=call.call_id, name=call.name, status="ok", output="ok", meta={})


class _AlwaysCompacting:
    """每轮都压一次（模拟上下文装不住时的压缩抖动）。"""

    async def compact(self, req, **_kwargs) -> CompactionResult:
        return CompactionResult(
            request=req,
            kept_items=3,
            estimated_tokens_before=1000,
            estimated_tokens_after=600,
            context_window=1000,
            context_window_source="caps",
            trigger="pressure",
            dropped=[{"action": "drop", "index": 0}],
        )


class _ChangingRuntime(_ReadOnlyRuntime):
    """每次返回不同的内容（模拟「同样的命令，但世界变了」）。"""

    def __init__(self) -> None:
        self.rounds = 0

    async def execute(self, call, *, session_id=None, request_id=None, context=None):  # type: ignore[override]
        self.rounds += 1
        return ToolOutcome(
            call_id=call.call_id,
            name=call.name,
            status="ok",
            output=f"第 {self.rounds} 次的结果不一样",
            meta={},
        )


def _system_texts(request: Any) -> list[str]:
    return [
        "".join(part.text or "" for part in item.content)
        for item in request.items
        if item.type == "message" and item.role == "system"
    ]


def _nudges(llm: _ScriptedLLM, marker: str) -> list[str]:
    return [
        text
        for request in llm.requests
        for text in _system_texts(request)
        if marker in text
    ]


def _same_call(name: str, arguments: dict[str, Any], times: int) -> list[dict[str, Any]]:
    return [{"name": name, "arguments": dict(arguments)} for _ in range(times)]


def _fresh_rounds(times: int) -> list[dict[str, Any]]:
    """每一轮都换一个没搜过的符号：信息是新的，不该被提醒。"""
    return [
        {"name": "bash", "arguments": {"command": f"grep -n 'symbol_{index}' crates/server/src/api.rs"}}
        for index in range(times)
    ]


def _silence_thresholds(agent: Any) -> None:
    agent.no_progress_nudge_rounds = 0
    agent.no_progress_compaction_rounds = 0
    agent.no_progress_silence_rounds = 0


async def _run(harness, llm: _ScriptedLLM, runtime: Any) -> list[StreamEvent]:
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    harness.provide(TOOL_RUNTIME_CAPABILITY, runtime, plugin_id="test.runtime")
    return await collect(
        harness.kernel.stream_chat(make_request(conversation_id="c1"), make_rc())
    )


async def test_repeated_reads_nudge_once_but_never_stop(harness):
    """连续读同一处：第 3 轮提醒一次并点名重复目标，但这一轮继续跑完。"""
    harness.kernel.config.agent.no_progress_nudge_rounds = 3
    llm = _ScriptedLLM(_same_call("read", {"path": "a.rs", "offset": 0, "limit": 80}, 12))

    events = await _run(harness, llm, _ReadOnlyRuntime())

    assert events[-1].type == "end" and events[-1].finish_reason == "stop"
    assert llm.rounds == 13, "提醒不阻断：脚本跑完才收尾"
    nudged = _nudges(llm, "打转提醒")
    assert len(set(nudged)) == 1, "同一类提醒每 turn 只发一次"
    assert "a.rs" in nudged[0], "提醒要点名重复读的地方，而不是泛泛说「没有进展」"


async def test_fresh_evidence_every_round_draws_no_nudge(harness):
    """回归：每轮读的都是没读过的内容，跑 30 轮也不许提醒（线上误杀的那种轮次）。"""
    harness.kernel.config.agent.no_progress_nudge_rounds = 3
    llm = _ScriptedLLM(_fresh_rounds(30))

    events = await _run(harness, llm, _ReadOnlyRuntime())

    assert events[-1].type == "end" and events[-1].finish_reason == "stop"
    assert llm.rounds == 31
    assert _nudges(llm, "打转提醒") == []


async def test_same_call_with_changed_output_counts_as_progress(harness):
    """参数一模一样、但读回来的内容变了：算新信息，不提醒。"""
    harness.kernel.config.agent.no_progress_nudge_rounds = 3
    llm = _ScriptedLLM(_same_call("bash", {"command": "git status --short"}, 12))

    events = await _run(harness, llm, _ChangingRuntime())

    assert events[-1].type == "end" and events[-1].finish_reason == "stop"
    assert llm.rounds == 13
    assert _nudges(llm, "打转提醒") == []


async def test_reread_of_a_covered_range_is_a_repeat(harness):
    """换 offset 重读已经读过的行区间：没有新信息，按重复计并点名区间。"""
    harness.kernel.config.agent.no_progress_nudge_rounds = 2
    calls = [{"name": "read", "arguments": {"path": "a.rs", "offset": 0, "limit": 100}}]
    calls += [
        {"name": "read", "arguments": {"path": "a.rs", "offset": 0, "limit": 50}}
        for _ in range(11)
    ]
    llm = _ScriptedLLM(calls)

    events = await _run(harness, llm, _ReadOnlyRuntime())

    assert events[-1].type == "end" and events[-1].finish_reason == "stop"
    assert llm.rounds == 13, "提醒之后照样跑完"
    nudged = _nudges(llm, "打转提醒")
    assert len(set(nudged)) == 1
    assert "a.rs:0-50" in nudged[0], "账单要说清是「同一段又读了一遍」"


async def test_compaction_thrash_nudges_without_stopping(harness):
    """压缩抖动：到线提醒一次「瓶颈是上下文」，但绝不收口。"""
    agent = harness.kernel.config.agent
    _silence_thresholds(agent)
    agent.no_progress_compaction_rounds = 6
    llm = _ScriptedLLM(_fresh_rounds(10))

    harness.kernel.capabilities.provide(
        "context_compactor", "test.compactor", _AlwaysCompacting()
    )
    events = await _run(harness, llm, _ReadOnlyRuntime())

    assert events[-1].type == "end" and events[-1].finish_reason == "stop"
    assert llm.rounds == 11
    nudged = _nudges(llm, "上下文抖动")
    assert len(set(nudged)) == 1
    assert "压缩" in nudged[0] and "6" in nudged[0]


async def test_silent_readonly_nudge_fires_once(harness):
    """只读长跑且一句话不说：提醒一次「先说一句或先落盘」，照常跑完。"""
    agent = harness.kernel.config.agent
    agent.no_progress_nudge_rounds = 0
    agent.no_progress_compaction_rounds = 0
    agent.no_progress_silence_rounds = 3
    llm = _ScriptedLLM(_fresh_rounds(8))

    events = await _run(harness, llm, _ReadOnlyRuntime())

    assert events[-1].type == "end" and events[-1].finish_reason == "stop"
    assert llm.rounds == 9
    nudged = _nudges(llm, "进度提醒")
    assert len(set(nudged)) == 1


async def test_nudges_can_be_disabled(harness):
    """三个阈值都设 0 时完全关闭。"""
    _silence_thresholds(harness.kernel.config.agent)
    llm = _ScriptedLLM(_same_call("read", {"path": "a.rs", "offset": 0, "limit": 80}, 6))

    events = await _run(harness, llm, _ReadOnlyRuntime())

    assert events[-1].type == "end" and events[-1].finish_reason == "stop"
    assert llm.rounds == 7
    assert _nudges(llm, "打转提醒") == []
    assert _nudges(llm, "进度提醒") == []

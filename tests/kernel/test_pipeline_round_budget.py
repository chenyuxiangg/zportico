"""单轮轮次上限：token 管不到的长跑，用「跑了几轮」兜住。

线上 `sess_af504f650fd04a21`（zos 特性开发1）一轮 370 回合、28 分钟，输入 token
从未越线，退化却出现在第 ~340 回合——轮次本身是变量。这里锁三条：

1. 到线按**预算暂停**收口（`finish_reason=budget`），不是失败；
2. 报告里写清「几轮 / 上限多少」，事件里带 `limits.max_rounds` 与 `reason=rounds`；
3. 到上限的 80% 先提醒一次「先落盘」，每 turn 只提醒一次。
"""

from __future__ import annotations

from typing import Any

from helpers import collect, make_rc, make_request

from portico.kernel.harness import FakeLLMProvider
from portico.kernel.tooling import TOOL_RUNTIME_CAPABILITY, ToolDecision, ToolOutcome
from portico.kernel.types import StreamEvent, Usage


class _AlwaysToolLLM(FakeLLMProvider):
    """每一轮都发一个工具调用；没有上限就会一直跑下去。

    `stop_after` 用来给「不按轮次收口」的用例收尾：到了就正常给结论。
    """

    def __init__(self, stop_after: int | None = None) -> None:
        super().__init__()
        self.rounds = 0
        self.stop_after = stop_after

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        self.rounds += 1
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        if self.stop_after is not None and self.rounds > self.stop_after:
            yield StreamEvent(type="text.delta", index=0, text="结论。")
            yield StreamEvent(type="end", finish_reason="stop")
            return
        yield StreamEvent(
            type="tool_call.done",
            call_id=f"call_{self.rounds}",
            name="bash",
            arguments={"command": f"echo {self.rounds}"},
        )
        yield StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1))
        yield StreamEvent(type="end", finish_reason="tool_calls")


class _Runtime:
    async def decide(self, call, *, session_id=None, request_id=None, requested_approval=False):
        return ToolDecision(action="execute")

    async def execute(self, call, *, session_id=None, request_id=None, context=None):  # type: ignore[override]
        return ToolOutcome(call_id=call.call_id, name=call.name, status="ok", output="ok", meta={})


def _text(item: Any) -> str:
    return "".join(part.text or "" for part in item.content)


async def _run(harness, llm: _AlwaysToolLLM) -> list[StreamEvent]:
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    harness.provide(TOOL_RUNTIME_CAPABILITY, _Runtime(), plugin_id="test.runtime")
    return await collect(
        harness.kernel.stream_chat(make_request(conversation_id="c1"), make_rc())
    )


async def test_round_limit_pauses_turn_as_budget(harness):
    agent = harness.kernel.config.agent
    agent.max_turn_rounds = 3
    llm = _AlwaysToolLLM()
    paused: list[dict[str, Any]] = []
    harness.kernel.events.subscribe(
        "budget.paused", lambda name, payload: paused.append(payload)
    )

    events = await _run(harness, llm)

    assert llm.rounds == 3, "到 3 轮就停，不再多跑"
    assert events[-1].type == "end" and events[-1].finish_reason == "budget"
    report = "".join(ev.text or "" for ev in events if ev.type == "text.delta")
    assert "3 轮模型调用" in report
    assert len(paused) == 1
    assert paused[0]["limits"]["max_rounds"] == 3
    assert paused[0]["reason"] == "rounds"


async def test_round_limit_is_off_by_default(harness):
    llm = _AlwaysToolLLM(stop_after=6)
    # 默认 0：不按轮次收口，跑满 6 轮由模型自己给结论。
    events = await _run(harness, llm)
    assert llm.rounds == 7
    assert events[-1].finish_reason == "stop"


async def test_round_warning_fires_once_before_the_limit(harness):
    agent = harness.kernel.config.agent
    agent.max_turn_rounds = 5  # 80% = 4 轮时提醒
    llm = _AlwaysToolLLM()

    await _run(harness, llm)

    warned = [
        _text(item)
        for request in llm.requests
        for item in request.items
        if item.type == "message" and item.role == "system" and "[轮次提醒]" in _text(item)
    ]
    assert len(warned) == 1, "每 turn 只提醒一次"
    assert "距单轮上限 5 轮" in warned[0]

"""退化正文（动作复读）的折叠与提醒。

线上案例 `sess_af504f650fd04a21`（zos 特性开发1）第 350 轮后：8 条
「现在调用。执行。好。」连发，每条后面都跟着**合法**的工具调用——
字符级判据（`degenerate_output`）与悬空计划判据（`_looks_like_dangling_plan`）
都不命中，退化靠「正文回灌下一轮」自我强化了 4 分钟。

这里锁三条：
1. 命中的正文折叠成占位再入库，工具调用原样保留；
2. 下一次请求里出现一条「退化提醒」，位置在工具结果之后（不能打断配对）；
3. 开关关掉时行为回到旧样（正文原样保留、不提醒）。
"""

from __future__ import annotations

from typing import Any

from helpers import collect, make_rc, make_request

from portico.kernel.harness import FakeLLMProvider
from portico.kernel.tooling import TOOL_RUNTIME_CAPABILITY, ToolDecision, ToolOutcome
from portico.kernel.types import StreamEvent

FILLER = """现在调用。

执行。

好。

调用。

执行。

我调用。

（停止空转，直接调用。）"""


class _FillerLLM(FakeLLMProvider):
    """第 1 轮：退化正文 + 一个合法工具调用；第 2 轮正常收尾。"""

    def __init__(self) -> None:
        super().__init__()
        self.rounds = 0

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        self.rounds += 1
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        if self.rounds == 1:
            yield StreamEvent(type="text.delta", index=0, text=FILLER)
            yield StreamEvent(
                type="tool_call.done",
                call_id="call_1",
                name="bash",
                arguments={"command": "ls"},
            )
            yield StreamEvent(type="end", finish_reason="tool_calls")
            return
        yield StreamEvent(type="text.delta", index=0, text="结论。")
        yield StreamEvent(type="end", finish_reason="stop")


class _Runtime:
    async def decide(self, call, *, session_id=None, request_id=None, requested_approval=False):
        return ToolDecision(action="execute")

    async def execute(self, call, *, session_id=None, request_id=None, context=None):  # type: ignore[override]
        return ToolOutcome(call_id=call.call_id, name=call.name, status="ok", output="ok", meta={})


def _text(item: Any) -> str:
    return "".join(part.text or "" for part in item.content)


def _assistant_texts(request: Any) -> list[str]:
    return [
        _text(item)
        for item in request.items
        if item.type == "message" and item.role == "assistant"
    ]


def _filler_nudges(request: Any) -> list[str]:
    return [
        _text(item)
        for item in request.items
        if item.type == "message" and item.role == "system" and "退化提醒" in _text(item)
    ]


async def _run(harness, llm: _FillerLLM) -> list[StreamEvent]:
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    harness.provide(TOOL_RUNTIME_CAPABILITY, _Runtime(), plugin_id="test.runtime")
    return await collect(
        harness.kernel.stream_chat(make_request(conversation_id="c1"), make_rc())
    )


async def test_filler_text_is_collapsed_and_nudged(harness):
    llm = _FillerLLM()
    published: list[dict[str, Any]] = []
    harness.kernel.events.subscribe(
        "turn.filler", lambda name, payload: published.append(payload)
    )

    events = await _run(harness, llm)

    assert events[-1].type == "end" and events[-1].finish_reason == "stop"
    folded = [ev for ev in events if ev.type == "text.done"]
    assert folded, "实时通道要发一次 text.done，前端据此把复读折成占位"
    assert "复述动作" in (folded[0].text or "")
    assert len(published) == 1, "一次退化一条事件，供复盘查原文"
    assert "动作复读" in published[0]["reason"]
    assert len(published[0]["tail"]) > 0

    second = llm.requests[1]
    # 占位只给人看：下一次请求里不能带它（模型会照抄占位），原复读也不在。
    assert "（模型在复述动作" not in "".join(_assistant_texts(second))
    assert "现在调用" not in "".join(_assistant_texts(second))
    nudges = _filler_nudges(second)
    assert len(nudges) == 1, "同一 turn 只提醒一次（limit=2，但只发生一轮退化）"
    assert "直接发出需要的工具调用" in nudges[0]
    # 折叠只影响正文：那个 function_call 仍在，并且后面紧跟着它的结果。
    index = next(i for i, item in enumerate(second.items) if item.type == "function_call")
    assert second.items[index + 1].type == "function_call_output"
    # 提醒排在最后（工具结果之后）。
    assert second.items[-1].type == "message" and "退化提醒" in _text(second.items[-1])


async def test_guard_off_keeps_original_text(harness):
    harness.kernel.config.agent.filler_loop_guard = False
    llm = _FillerLLM()

    events = await _run(harness, llm)

    assert events[-1].type == "end"
    second = llm.requests[1]
    assert "现在调用" in "".join(_assistant_texts(second))
    assert _filler_nudges(second) == []


async def test_zero_nudge_limit_collapses_without_reminder(harness):
    harness.kernel.config.agent.filler_nudge_limit = 0
    llm = _FillerLLM()

    events = await _run(harness, llm)

    assert events[-1].type == "end"
    second = llm.requests[1]
    assert "现在调用" not in "".join(_assistant_texts(second))
    assert "（模型在复述动作" not in "".join(_assistant_texts(second))
    assert _filler_nudges(second) == []


def test_collapse_marks_placeholder_as_display_only():
    """折叠产物仍以占位文本入库给人看，但带 `filler_collapsed` 标记、不进模型请求。"""
    from portico.kernel.pipeline import (
        FILLER_COLLAPSED_KIND,
        FILLER_PLACEHOLDER,
        _collapse_filler_text,
        _for_model,
    )
    from portico.kernel.types import ContentPart, Item

    items = [
        Item(
            type="message",
            role="assistant",
            content=[ContentPart(type="text", text="现在调用。\n\n执行。")],
        ),
        Item(type="function_call", call_id="c1", name="bash", arguments={"command": "ls"}),
    ]
    collapsed = _collapse_filler_text(items)
    assert collapsed[0].text() == FILLER_PLACEHOLDER
    assert (collapsed[0].vendor or {}).get("portico.kind") == FILLER_COLLAPSED_KIND
    # 只剔占位正文，工具调用照旧留着
    assert [item.type for item in _for_model(collapsed)] == ["function_call"]

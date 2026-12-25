"""提问通道的运行时行为（`ask_user`）。

提问与审批是两条路：提问等一个**答案**，审批等「准不准执行」。这里钉住：

- 提问挂起时建的是 human_inputs 记录，不是审批记录；
- 回答之后同一��调用恢复执行，答案原样回灌；
- 没人能回答时（子 Agent 没有人工入口）明确拒绝，而不是永远挂着。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from portico.kernel.errors import Conflict, InvalidRequest, NotFound
from portico.kernel.harness import PluginHarness
from portico.kernel.tooling import TOOL_RUNTIME_CAPABILITY, ToolCall

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "tool_runtime"


@pytest.fixture
async def runtime(make_harness):
    harness: PluginHarness = make_harness()
    harness.register_fakes()
    await harness.start()
    await harness.load(PLUGIN_DIR)
    try:
        yield harness.kernel.capabilities.get(TOOL_RUNTIME_CAPABILITY)
    finally:
        await harness.stop()


def _call(call_id: str = "q1", **arguments: Any) -> ToolCall:
    args: dict[str, Any] = {"question": "用哪个方案？"}
    args.update(arguments)
    return ToolCall(call_id=call_id, session_id="s1", name="ask_user", arguments=args)


async def test_question_suspends_without_creating_approval(runtime) -> None:
    """第一次判定：挂起，建的是提问记录，审批表是空的。"""
    decision = await runtime.decide(_call(), session_id="s1", request_id="r1")
    assert decision.action == "suspend"
    assert decision.human_input is not None
    assert decision.human_input.status == "pending"
    assert decision.human_input.question == "用哪个方案？"
    assert decision.approval is None, "提问不该带审批记录"
    assert runtime.list_approvals(session_id="s1") == []
    assert len(runtime.list_human_inputs(session_id="s1")) == 1


async def test_question_records_options(runtime) -> None:
    decision = await runtime.decide(
        _call(options=["A", "B"]), session_id="s1", request_id="r1"
    )
    assert decision.human_input is not None
    assert decision.human_input.options == ["A", "B"]


async def test_answered_question_executes_and_feeds_answer_back(runtime) -> None:
    """回答之后：判定放行，答案作为工具结果回到模型。"""
    first = await runtime.decide(_call(), session_id="s1", request_id="r1")
    assert first.human_input is not None
    record = runtime.answer_human_input(
        first.human_input.input_id, session_id="s1", answer="方案 A"
    )
    assert record.status == "answered"
    assert record.answer == "方案 A"

    second = await runtime.decide(_call(), session_id="s1", request_id="r1")
    assert second.action == "execute"

    outcome = await runtime.execute(_call(), session_id="s1")
    assert outcome.status == "ok"
    assert "方案 A" in str(outcome.output)


async def test_answering_twice_is_idempotent(runtime) -> None:
    first = await runtime.decide(_call(), session_id="s1", request_id="r1")
    assert first.human_input is not None
    runtime.answer_human_input(first.human_input.input_id, session_id="s1", answer="A")
    again = runtime.answer_human_input(first.human_input.input_id, session_id="s1", answer="A")
    assert again.status == "answered"
    assert again.answer == "A"


async def test_answering_unknown_question_raises(runtime) -> None:
    with pytest.raises(NotFound):
        runtime.answer_human_input("hi_nope", session_id="s1", answer="A")


async def test_answering_other_session_raises(runtime) -> None:
    first = await runtime.decide(_call(), session_id="s1", request_id="r1")
    assert first.human_input is not None
    with pytest.raises(NotFound):
        runtime.answer_human_input(first.human_input.input_id, session_id="other", answer="A")


async def test_question_without_answer_cannot_execute(runtime) -> None:
    """还没回答就执行：必须明确拒绝，不能让模型拿到空答案。"""
    await runtime.decide(_call(), session_id="s1", request_id="r1")
    outcome = await runtime.execute(_call(), session_id="s1")
    assert outcome.status == "denied"
    assert outcome.error is not None
    assert outcome.error.code == "APPROVAL_UNAVAILABLE"


async def test_denied_question_is_rejected_not_left_pending(runtime) -> None:
    """没人能回答时（子 Agent）：记录收成 denied，执行侧明确拒绝。"""
    await runtime.decide(_call(), session_id="s1", request_id="r1")
    runtime.deny_human_input("q1", session_id="s1")
    records = runtime.list_human_inputs(session_id="s1")
    assert records[0].status == "denied"
    outcome = await runtime.execute(_call(), session_id="s1")
    assert outcome.status == "denied"


async def test_resume_call_rejects_unanswered_question(runtime) -> None:
    first = await runtime.decide(_call(), session_id="s1", request_id="r1")
    assert first.human_input is not None
    with pytest.raises(InvalidRequest):
        runtime.resume_call("q1", session_id="s1", decision="answered")


async def test_empty_question_is_not_suspended(runtime) -> None:
    """问题本身是空的：直接执行去报参数错，不要挂起等一个不会来的答案。"""
    decision = await runtime.decide(
        ToolCall(call_id="q2", session_id="s1", name="ask_user", arguments={"question": "  "}),
        session_id="s1",
        request_id="r1",
    )
    assert decision.action == "execute"
    assert runtime.list_human_inputs(session_id="s1") == []


async def test_question_store_is_separate_from_approval_store(runtime) -> None:
    """两张表互不干扰：审批里没有提问，提问里也没有审批。"""
    await runtime.decide(_call(), session_id="s1", request_id="r1")
    assert runtime.list_approvals(session_id="s1") == []
    assert len(runtime.list_human_inputs(session_id="s1")) == 1
    assert runtime.list_all_human_inputs(status="pending")[0].call_id == "q1"


async def test_answering_twice_with_different_answer_conflicts(runtime) -> None:
    first = await runtime.decide(_call(), session_id="s1", request_id="r1")
    assert first.human_input is not None
    runtime.answer_human_input(first.human_input.input_id, session_id="s1", answer="A")
    with pytest.raises(Conflict):
        runtime.answer_human_input(first.human_input.input_id, session_id="s1", answer="B")


async def test_close_approval_expires_pending_question(runtime) -> None:
    """被新消息顶掉时提问也要收口：只关审批表会让一条作废的提问永远挂着。"""
    await runtime.decide(_call(), session_id="s1", request_id="r1")
    assert runtime.list_human_inputs(session_id="s1", status="pending")

    runtime.close_approval("q1", session_id="s1")

    records = runtime.list_human_inputs(session_id="s1")
    assert [record.status for record in records] == ["expired"]
    with pytest.raises(Conflict):
        runtime.answer_human_input(records[0].input_id, session_id="s1", answer="A")
    with pytest.raises(Conflict):
        runtime.resume_call("q1", session_id="s1", decision="answered")

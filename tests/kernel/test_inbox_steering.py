"""契约测试：管线在步骤边界领取插话，下一步开始时落定，轮次提前结束时放回。

对应 docs/dsh-alignment-spec.md 的判据 3、4（管线这一侧）：

- 领取不等于删掉：能力返回 `InboxClaim`（条目 + claim_id）；
- 下一步 `step.start` 发布后落定（settle）；
- 轮次在下一步开始前结束（收尾、挂起、失败、取消）→ 整批放回（release）；
- 轮次收尾前把插话排空：steer 让轮次保持打开（修掉「next_step 永不派发」）。
"""

from __future__ import annotations

from typing import Any

from helpers import make_rc, make_request

from portico.kernel.harness import FakeLLMProvider
from portico.kernel.tooling import TOOL_RUNTIME_CAPABILITY, ToolDecision, ToolOutcome
from portico.kernel.types import ContentPart, InboxClaim, Item, StreamEvent, Usage


class _FakeInbox:
    """最小收件箱能力：第一次领取给一批插话，之后给 None。"""

    def __init__(self, texts: list[str] | None = None) -> None:
        self.texts = texts if texts is not None else ["插一句"]
        self.taken = 0
        self.settled: list[str] = []
        self.released: list[tuple[str, str]] = []

    def take_steering(self, session_id: str) -> InboxClaim | None:
        del session_id
        self.taken += 1
        if self.taken > 1 or not self.texts:
            return None
        return InboxClaim(
            items=[
                Item(
                    type="message",
                    role="user",
                    content=[ContentPart(type="text", text=text)],
                )
                for text in self.texts
            ],
            claim_id="claim_1",
        )

    def settle_steering(self, session_id: str, claim_id: str) -> None:
        del session_id
        self.settled.append(claim_id)

    def release_steering(self, session_id: str, claim_id: str, reason: str) -> None:
        del session_id
        self.released.append((claim_id, reason))


class _ToolThenTextLLM(FakeLLMProvider):
    """第一轮给一个工具调用（带用量），第二轮给正文。"""

    def __init__(self) -> None:
        super().__init__()
        self.rounds = 0

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        self.rounds += 1
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        if self.rounds == 1:
            yield StreamEvent(
                type="tool_call.done", call_id="call_1", name="echo", arguments={"text": "读"}
            )
            yield StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1))
            yield StreamEvent(type="end", finish_reason="tool_calls")
            return
        yield StreamEvent(type="text.delta", index=0, text="好的")
        yield StreamEvent(type="usage", usage=Usage(input_tokens=1, output_tokens=1))
        yield StreamEvent(type="end", finish_reason="stop")


class _TightBudget:
    """单轮预算只有 1 个输入 token：第一轮跑完就触发预算闸门。"""

    def detached_limits(self, req):  # noqa: ANN001 - 能力接口按鸭子类型调用
        del req
        return (1, 0.0)


class _TextLLM(FakeLLMProvider):
    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(type="text.delta", index=0, text="好的")
        yield StreamEvent(type="usage", usage=Usage(input_tokens=1, output_tokens=1))
        yield StreamEvent(type="end", finish_reason="stop")


class _FakeRuntime:
    """最小工具运行时：调用一次就返回 ok。"""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def decide(self, call, *, session_id=None, request_id=None, requested_approval=False):
        return ToolDecision(action="execute")

    async def execute(self, call, *, session_id=None, request_id=None, context=None):  # type: ignore[override]
        self.calls.append(call)
        return ToolOutcome(call_id=call.call_id, name=call.name, status="ok", output="读完")


def _request():
    return make_request(conversation_id="sess_steer")


async def test_steering_is_settled_when_the_next_step_starts(harness):
    """工具回合结束后领取插话 → 下一轮 step.start 落定，不再放回。"""
    llm = _ToolThenTextLLM()
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    harness.provide(TOOL_RUNTIME_CAPABILITY, _FakeRuntime(), plugin_id="test.runtime")
    inbox = _FakeInbox()
    harness.provide("session_inbox", inbox, plugin_id="test.inbox")

    events = [ev async for ev in harness.kernel.stream_chat(_request(), make_rc())]

    assert inbox.taken >= 1
    assert inbox.settled == ["claim_1"]
    assert inbox.released == []
    assert not any(ev.type == "error" for ev in events)
    # 第二轮请求里真的带上了这句插话。
    second = llm.requests[-1]
    assert any("插一句" in (part.text or "") for item in second.items for part in item.content)


async def test_steering_is_released_when_the_turn_ends_before_the_next_step(harness):
    """领取之后、下一步开始之前轮次就结束（这里是预算闸门收尾）→ 整批放回。"""
    llm = _ToolThenTextLLM()
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    harness.provide(TOOL_RUNTIME_CAPABILITY, _FakeRuntime(), plugin_id="test.runtime")
    harness.provide("turn_budget", _TightBudget(), plugin_id="test.budget")
    inbox = _FakeInbox()
    harness.provide("session_inbox", inbox, plugin_id="test.inbox")

    events = [ev async for ev in harness.kernel.stream_chat(_request(), make_rc())]

    # 预算闸门在 step.start 之前收尾：这一轮没有第二步。
    assert any(ev.type == "end" and ev.finish_reason == "budget" for ev in events)
    assert inbox.taken == 1
    assert inbox.settled == []
    assert inbox.released == [("claim_1", "turn_ended")]


async def test_turn_end_drains_steering_and_keeps_the_turn_open(harness):
    """没有工具调用的一轮：收尾前把插话排空，再开一步——插话不再跨轮留在队列里。"""
    llm = _TextLLM()
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    inbox = _FakeInbox(["收尾时补一句"])
    harness.provide("session_inbox", inbox, plugin_id="test.inbox")

    events = [ev async for ev in harness.kernel.stream_chat(_request(), make_rc())]

    assert inbox.taken >= 1
    assert len(llm.requests) == 2, "插话必须让这一轮再开一步，而不是等下一轮"
    second = llm.requests[-1]
    assert any("收尾时补一句" in (part.text or "") for item in second.items for part in item.content)
    assert inbox.settled == ["claim_1"]
    assert inbox.released == []
    assert not any(ev.type == "error" for ev in events)


async def test_empty_steering_batch_is_released_not_swallowed(harness):
    """领到了却一条都用不了：放回队首，不让这条消息悄悄消失。"""
    llm = _TextLLM()
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    inbox = _FakeInbox(["   "])  # 只有空白：管线会判成没有内容
    harness.provide("session_inbox", inbox, plugin_id="test.inbox")

    [ev async for ev in harness.kernel.stream_chat(_request(), make_rc())]

    assert inbox.taken >= 1
    assert inbox.settled == []
    assert inbox.released and inbox.released[0][0] == "claim_1"

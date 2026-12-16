from __future__ import annotations

from typing import Any

from helpers import collect, make_rc, make_request

from portico.kernel.errors import UpstreamError
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.tooling import TOOL_RUNTIME_CAPABILITY, ToolDecision, ToolOutcome
from portico.kernel.types import StreamEvent


class _FailAfterToolLLM(FakeLLMProvider):
    """第一轮给一个工具调用，第二轮报错：复现「跑到一半才失败」的轮次。"""

    def __init__(self) -> None:
        super().__init__()
        self.rounds = 0

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        self.rounds += 1
        if self.rounds == 1:
            yield StreamEvent(type="start", model="fake-model", provider="fake")
            yield StreamEvent(
                type="tool_call.done", call_id="call_1", name="echo", arguments={"text": "读"}
            )
            yield StreamEvent(type="end", finish_reason="tool_calls")
            return
        raise UpstreamError("预算用完了")


class _FakeRuntime:
    """最小工具运行时：调用一次就返回 ok。"""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def decide(self, call, *, session_id=None, request_id=None, requested_approval=False):
        return ToolDecision(action="execute")

    async def execute(self, call, *, session_id=None, request_id=None, context=None):  # type: ignore[override]
        self.calls.append(call)
        return ToolOutcome(
            call_id=call.call_id,
            name=call.name,
            status="ok",
            output="读完",
            meta={"path": "doc/设计方案.md", "diff": "@@ -1 +1 @@"},
        )


async def test_failed_turn_keeps_items_produced_before_the_failure(harness):
    """跑到一半才失败的一轮：已经产生的条目要留在 llm.completed 的载荷里。

    丢掉它们等于把这一轮做过的事从记录里抹掉——界面上的「本轮产出」拿不到
    写文件的结果，用户只看到一句报错（线上真实案例：一轮跑了 172 圈、
    改了 4 个文件，撞上厂商预算上限失败后，改过的文件一个都看不到）。
    """
    llm = _FailAfterToolLLM()
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    runtime = _FakeRuntime()
    harness.provide(TOOL_RUNTIME_CAPABILITY, runtime, plugin_id="test.runtime")

    completed: list[dict] = []
    harness.kernel.events.subscribe(
        "llm.completed", lambda name, payload: completed.append(payload)
    )

    events = await collect(harness.kernel.stream_chat(make_request(), make_rc()))
    assert any(ev.type == "error" for ev in events)
    # 失败的一轮是后台任务收尾的，等它把 llm.completed 发出来。
    await harness.kernel.drain()

    assert completed and completed[0]["status"] == "failed"
    # 工具真的跑过了：调用与结果两条都在。
    assert runtime.calls and runtime.calls[0].name == "echo"
    items = completed[0]["items"]
    assert [item["type"] for item in items] == ["function_call", "function_call_output"]
    assert items[1]["vendor"]["meta"]["path"] == "doc/设计方案.md"


async def test_stream_chat_emits_ordered_events_and_finalizes(harness):
    kernel = harness.kernel
    seen: list = []
    kernel.events.subscribe("request.*", lambda name, payload: seen.append(name))
    kernel.events.subscribe("llm.completed", lambda name, payload: seen.append((name, payload["status"])))

    events = await collect(kernel.stream_chat(make_request(), make_rc()))
    assert [e.type for e in events] == ["start", "text.delta", "usage", "end"]
    assert [e.seq for e in events] == [1, 2, 3, 4]
    assert all(e.request_id == "req_1" for e in events)
    assert "request.started" in seen and "request.finished" in seen
    assert ("llm.completed", "completed") in seen

    bound = harness.fake_llm.requests[0]
    assert bound.model == "fake/fake-model"
    assert bound.deployment is not None


async def test_closing_stream_cancels_upstream_and_records_cancelled(harness):
    kernel = harness.kernel
    completed: list[dict] = []
    kernel.events.subscribe("llm.completed", lambda name, payload: completed.append(payload))
    harness.fake_llm.delay = 0.01

    agen = kernel.stream_chat(make_request(), make_rc())
    first = await agen.__anext__()
    assert first.type == "start"
    await agen.aclose()
    assert harness.fake_llm.closed is True

    await kernel.drain()
    assert completed and completed[0]["status"] == "cancelled"


async def test_unknown_model_yields_no_candidate_error(harness):
    events = await collect(harness.kernel.stream_chat(make_request(model="ghost"), make_rc()))
    assert [e.type for e in events] == ["error", "end"]
    assert events[0].code == "no_candidate"


async def test_required_caps_filter_candidates(harness):
    events = await collect(
        harness.kernel.stream_chat(make_request(model="novision", required_caps={"vision"}), make_rc())
    )
    assert events[0].code == "no_candidate"

    events = await collect(
        harness.kernel.stream_chat(make_request(model="novision", required_caps={"tools"}), make_rc())
    )
    assert events[0].code == "no_candidate"


async def test_same_conversation_allows_only_one_generation(harness):
    harness.fake_llm.delay = 0.05
    first = harness.kernel.stream_chat(make_request(conversation_id="c1"), make_rc())
    await first.__anext__()

    events = await collect(
        harness.kernel.stream_chat(
            make_request(id="req_2", conversation_id="c1"), make_rc(request_id="req_2")
        )
    )
    assert events[0].code == "conflict"

    await first.aclose()
    await harness.kernel.drain()


async def test_complete_chat_returns_assembled_response(harness):
    resp = await harness.kernel.complete_chat(make_request(), make_rc())
    assert resp.status == "completed"
    assert resp.usage.output_tokens == 2
    assert resp.items[0].text() == "你好"
    assert resp.provider == "fake" and resp.model == "fake-model"


async def test_fake_llm_script_can_be_customized(harness):
    harness.fake_llm.script = [
        StreamEvent(type="text.delta", index=0, text="hi"),
        StreamEvent(type="end", finish_reason="stop"),
    ]
    events = await collect(harness.kernel.stream_chat(make_request(), make_rc()))
    assert [e.type for e in events] == ["text.delta", "end"]

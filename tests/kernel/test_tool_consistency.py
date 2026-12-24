"""契约测试：提示词与请求工具必须同源；模型吐文本工具标记的轮次不得算完成。

对应 docs/dsh-alignment-spec.md 的判据 2 与判据 8。
"""

from __future__ import annotations

from helpers import collect, make_rc, make_request

from portico.kernel.harness import FakeLLMProvider
from portico.kernel.types import StreamEvent, SystemBlock, ToolDef, Usage


def _tool_block(name: str) -> SystemBlock:
    return SystemBlock(name=f"tool:{name}", order=1000, text=f"{name} 的用法")


async def test_prompt_advertising_tools_without_request_tools_is_refused(harness):
    """提示词说有 bash、请求里一个工具都没有：这种请求一律不发。"""
    req = make_request(system_blocks=[_tool_block("bash")], tools=[])
    events = await collect(harness.kernel.stream_chat(req, make_rc()))

    assert [ev.type for ev in events] == ["error", "end"]
    assert events[0].code == "tool_set_inconsistent"
    # 一个字节都没发给上游——这正是线上那一轮「静默降级」的反面
    assert harness.fake_llm.requests == []


async def test_partially_missing_tools_are_also_refused(harness):
    """只缺一部分同样不能发：模型会以为那个工具可用。"""
    req = make_request(
        system_blocks=[_tool_block("bash"), _tool_block("read")],
        tools=[ToolDef(name="bash")],
    )
    events = await collect(harness.kernel.stream_chat(req, make_rc()))

    assert events[0].code == "tool_set_inconsistent"
    assert harness.fake_llm.requests == []


async def test_tools_without_prompt_blocks_are_allowed(harness):
    """反方向只记日志：图模式的子请求本来就不带 per-tool guidance 块。"""
    req = make_request(system_blocks=[], tools=[ToolDef(name="bash")])
    events = await collect(harness.kernel.stream_chat(req, make_rc()))

    assert not any(ev.type == "error" for ev in events)
    assert harness.fake_llm.requests


async def test_generic_tool_block_without_tools_is_fine(harness):
    """`tool:generic` 是「没拿到工具名单」时的兜底块，不宣传具体工具。"""
    req = make_request(
        system_blocks=[SystemBlock(name="tool:generic", order=1000, text="按需用工具")],
        tools=[],
    )
    events = await collect(harness.kernel.stream_chat(req, make_rc()))

    assert not any(ev.type == "error" for ev in events)
    assert harness.fake_llm.requests


class _MarkupLLM(FakeLLMProvider):
    """正文里吐 DSML 工具调用标记、一个结构化工具调用都没有。"""

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(
            type="text.delta",
            index=0,
            text='<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="bash">',
        )
        yield StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=9))
        yield StreamEvent(type="end", finish_reason="stop")


async def test_tool_call_markup_turn_is_not_completed(harness):
    """模型把工具调用写成文本标记：这一轮必须失败，不能报 completed。"""
    llm = _MarkupLLM()
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    completed: list[dict] = []
    harness.kernel.events.subscribe(
        "llm.completed", lambda name, payload: completed.append(payload)
    )

    events = await collect(harness.kernel.stream_chat(make_request(), make_rc()))
    assert any(ev.type == "error" and ev.code == "tool_call_markup" for ev in events)
    # 失败的一轮是后台任务收尾的，等它把 llm.completed 发出来。
    await harness.kernel.drain()

    assert completed and completed[0]["status"] == "failed"
    assert completed[0]["error"]["code"] == "tool_call_markup"
    # 模型真的吐出来的东西要留着：证据不删。
    texts = [
        part.get("text") or ""
        for item in completed[0]["items"]
        if item.get("type") == "message"
        for part in item.get("content") or []
    ]
    assert any("DSML" in text for text in texts)


def _prose_block(name: str, advertises: list[str]) -> SystemBlock:
    """散文块：块名不是工具名，只能靠 `advertises` 声明它宣传了谁。"""
    return SystemBlock(name=name, order=500, text=f"{name} 的正文", advertises=advertises)


async def test_prose_block_advertising_a_missing_tool_is_refused(harness):
    """技能目录块声明宣传了 skill、请求里没有：与 tool:* 块同样一律不发。"""
    req = make_request(system_blocks=[_prose_block("skills", ["skill"])], tools=[])
    events = await collect(harness.kernel.stream_chat(req, make_rc()))

    assert events[0].code == "tool_set_inconsistent"
    assert harness.fake_llm.requests == []


async def test_prose_block_advertising_a_provided_tool_is_fine(harness):
    req = make_request(
        system_blocks=[_prose_block("agent:behavior", ["todo_write"])],
        tools=[ToolDef(name="todo_write")],
    )
    events = await collect(harness.kernel.stream_chat(req, make_rc()))

    assert not any(ev.type == "error" for ev in events)
    assert harness.fake_llm.requests


async def test_prose_block_without_declaration_is_not_checked(harness):
    """没声明 advertises 的散文块不参与判定：宁可少查，不误报。"""
    req = make_request(system_blocks=[_prose_block("agent:behavior", [])], tools=[])
    events = await collect(harness.kernel.stream_chat(req, make_rc()))

    assert not any(ev.type == "error" for ev in events)
    assert harness.fake_llm.requests


async def test_tool_block_and_prose_declaration_are_unioned(harness):
    """两类来源合起来判：tool: 块有 bash、散文声明了 skill，请求只给 bash。"""
    req = make_request(
        system_blocks=[_tool_block("bash"), _prose_block("skills", ["skill"])],
        tools=[ToolDef(name="bash")],
    )
    events = await collect(harness.kernel.stream_chat(req, make_rc()))

    assert events[0].code == "tool_set_inconsistent"
    assert harness.fake_llm.requests == []

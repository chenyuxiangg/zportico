"""契约测试：提示词与请求工具必须同源；模型吐文本工具标记的轮次不得算完成。

对应 docs/dsh-alignment-spec.md 的判据 2 与判据 8。
"""

from __future__ import annotations

from helpers import collect, make_rc, make_request

from portico.kernel.harness import FakeLLMProvider
from portico.kernel.tool_markup import find_tool_markup
from portico.kernel.tooling import TOOL_RUNTIME_CAPABILITY, ToolDecision, ToolOutcome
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
    marked: list[dict] = []
    harness.kernel.events.subscribe(
        "llm.completed", lambda name, payload: completed.append(payload)
    )
    harness.kernel.events.subscribe("turn.markup", lambda name, payload: marked.append(payload))

    events = await collect(harness.kernel.stream_chat(make_request(), make_rc()))
    assert any(ev.type == "error" and ev.code == "tool_call_markup" for ev in events)
    # 失败的一轮是后台任务收尾的，等它把 llm.completed 发出来。
    await harness.kernel.drain()

    assert completed and completed[0]["status"] == "failed"
    assert completed[0]["error"]["code"] == "tool_call_markup"
    # 坏范例不进历史：正文换成占位，原文只留在 turn.markup 事件里（证据不删，
    # 但不能当示例回灌给模型——线上就是残片被下一轮照抄）。
    texts = [
        part.get("text") or ""
        for item in completed[0]["items"]
        if item.get("type") == "message"
        for part in item.get("content") or []
    ]
    assert not any("DSML" in text for text in texts)
    assert any("已丢弃" in text for text in texts)
    assert marked and "DSML" in marked[0]["tail"]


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


# ---------------------------------------------------------------------------
# 判据 8 的恢复路径：能解析就复原成调用；解析不了清洗 + 重试一次；才判失败
# ---------------------------------------------------------------------------

_ECHO_TOOL = ToolDef(
    name="echo",
    parameters={
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    },
)

#: 线上原文（sess_2029c86c820842b0 seq 893）：只有闭标签的半截块。
_CLOSING_ONLY = "这两处都需要修正：</｜｜DSML｜｜ parameter>\n</｜｜DSML｜｜ calls>"

#: 完整块（同会话 seq 930 的形状，全角引号）：解析得出来，应当直接执行。
_FULL_BLOCK = (
    "现在清理临时文件并复核：\n\n"
    "<｜｜DSML｜｜tool_calls>\n"
    "<｜｜DSML｜｜invoke name=“echo”>\n"
    "<｜｜DSML｜｜parameter name=“text”>读</｜｜DSML｜｜parameter>\n"
    "</｜｜DSML｜｜invoke>\n"
    "</｜｜DSML｜｜tool_calls>"
)


def _script_text(text: str) -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text=text),
        StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=9)),
        StreamEvent(type="end", finish_reason="stop"),
    ]


def _script_call(call_id: str = "call_1") -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(
            type="tool_call.done", call_id=call_id, name="echo", arguments={"text": "读"}
        ),
        StreamEvent(type="end", finish_reason="tool_calls"),
    ]


def _script_final() -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text="好了"),
        StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=2)),
        StreamEvent(type="end", finish_reason="stop"),
    ]


class _ScriptedLLM(FakeLLMProvider):
    """按调用顺序消费脚本：第一轮吐标记、第二轮才真正调工具。"""

    def __init__(self, scripts: list[list[StreamEvent]]) -> None:
        super().__init__()
        self.scripts = list(scripts)

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        script = self.scripts.pop(0) if self.scripts else _script_final()
        for event in script:
            yield event


class _EchoRuntime:
    """最小工具运行时：执行一次记一次。"""

    def __init__(self) -> None:
        self.calls: list = []

    async def decide(self, call, *, session_id=None, request_id=None, requested_approval=False):
        return ToolDecision(action="execute")

    async def execute(self, call, *, session_id=None, request_id=None, context=None):  # type: ignore[override]
        self.calls.append(call)
        return ToolOutcome(
            call_id=call.call_id, name=call.name, status="ok", output="读完", meta={}
        )


def _has_markup(items) -> bool:
    """条目里有任何一条正文带标记就返回 True；兼容 Item 与 llm.completed 的字典。"""
    for item in items:
        if isinstance(item, dict):
            if item.get("type") != "message":
                continue
            text = "".join(
                part.get("text") or "" for part in item.get("content") or [] if isinstance(part, dict)
            )
        else:
            if item.type != "message":
                continue
            text = item.text()
        if text and find_tool_markup(text):
            return True
    return False


async def test_complete_markup_block_is_recovered_and_executed(harness):
    """完整块：直接复原成真正的调用执行，不判失败、也不重试。"""
    llm = _ScriptedLLM([_script_text(_FULL_BLOCK), _script_final()])
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    runtime = _EchoRuntime()
    harness.provide(TOOL_RUNTIME_CAPABILITY, runtime, plugin_id="test.runtime")

    events = await collect(harness.kernel.stream_chat(make_request(tools=[_ECHO_TOOL]), make_rc()))

    assert not any(ev.type == "error" for ev in events)
    assert [call.name for call in runtime.calls] == ["echo"]
    assert runtime.calls[0].arguments == {"text": "读"}
    # 复原的调用走正常链路：下一轮请求里 assistant 的 function_call 与工具结果都在
    second = llm.requests[1]
    assert any(item.type == "function_call" and item.name == "echo" for item in second.items)
    assert not _has_markup(second.items)


async def test_closing_only_fragment_is_redacted_and_retried(harness):
    """半截块解析不出来：清洗正文 + 重试一次，第二次正常调工具。"""
    llm = _ScriptedLLM([_script_text(_CLOSING_ONLY), _script_call(), _script_final()])
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    runtime = _EchoRuntime()
    harness.provide(TOOL_RUNTIME_CAPABILITY, runtime, plugin_id="test.runtime")

    events = await collect(harness.kernel.stream_chat(make_request(tools=[_ECHO_TOOL]), make_rc()))

    assert not any(ev.type == "error" for ev in events)
    assert [call.name for call in runtime.calls] == ["echo"]
    retry = llm.requests[1]
    assert not _has_markup(retry.items)
    assert any(
        item.type == "message" and item.role == "system" and "格式纠正" in item.text()
        for item in retry.items
    )


async def test_markup_retry_exhausted_ends_turn_without_failing(harness):
    """两轮都吐标记：重试用尽**不再判死整轮**，按「没发出调用」的可疑收尾结束。

    线上 sess_af504f650fd04a21：27 回合、200 秒、2.45M input 因为这一句全被
    作废，而且失败轮不续行，会话静默停了两小时。坏范例仍不进历史。
    """
    llm = _ScriptedLLM([_script_text(_CLOSING_ONLY), _script_text(_CLOSING_ONLY)])
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    harness.provide(TOOL_RUNTIME_CAPABILITY, _EchoRuntime(), plugin_id="test.runtime")

    completed: list[dict] = []
    exiting: list[dict] = []
    harness.kernel.events.subscribe(
        "llm.completed", lambda name, payload: completed.append(payload)
    )
    harness.kernel.events.subscribe(
        "turn.suspicious", lambda name, payload: exiting.append(payload)
    )
    events = await collect(harness.kernel.stream_chat(make_request(tools=[_ECHO_TOOL]), make_rc()))
    await harness.kernel.drain()

    assert not any(ev.type == "error" for ev in events)
    # 收尾帧与 turn.end 口径一致：dangling，而不是 failed。
    ends = [ev for ev in events if ev.type == "end"]
    assert ends and ends[-1].finish_reason == "dangling"
    assert completed and completed[0]["status"] == "completed"
    assert completed[0]["finish_reason"] == "dangling"
    assert exiting and exiting[-1]["reason"] == "markup"
    # 证据不留在历史里：条目正文已换成占位
    assert not _has_markup(completed[0]["items"])


async def test_bare_closing_tag_residue_is_stripped_from_history(harness):
    """厂商把 DSML 块转成结构化调用后留在正文末尾的裸 `</parameter>`：不入库。

    线上 sess_af504f650fd04a21 一轮 14 条残片里 12 条是这种（没有 DSML 字样），
    find_tool_markup 认不出来，原样进历史后模型照着写、越写越多。
    """
    residue = "这些常量来自 softtimer 和 task 的头文件，因此需要补齐 include 目录：</parameter>"
    round_with_call = [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text=residue),
        StreamEvent(
            type="tool_call.done", call_id="call_1", name="echo", arguments={"text": "读"}
        ),
        StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=9)),
        StreamEvent(type="end", finish_reason="tool_calls"),
    ]
    llm = _ScriptedLLM([round_with_call, _script_final()])
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    runtime = _EchoRuntime()
    harness.provide(TOOL_RUNTIME_CAPABILITY, runtime, plugin_id="test.runtime")

    events = await collect(harness.kernel.stream_chat(make_request(tools=[_ECHO_TOOL]), make_rc()))

    assert not any(ev.type == "error" for ev in events)
    # 调用照常执行，正文只少了那个残片
    assert [call.name for call in runtime.calls] == ["echo"]
    texts = [
        item.text()
        for item in llm.requests[1].items
        if item.type == "message" and item.role == "assistant"
    ]
    assert not any("</parameter>" in text for text in texts)
    assert any(text.endswith("include 目录：") for text in texts)


async def test_markup_retry_can_be_disabled(harness):
    """markup_retry_limit=0：回到「命中即判失败」的旧行为。"""
    harness.kernel.config.agent.markup_retry_limit = 0
    llm = _ScriptedLLM([_script_text(_CLOSING_ONLY)])
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    harness.provide(TOOL_RUNTIME_CAPABILITY, _EchoRuntime(), plugin_id="test.runtime")

    events = await collect(harness.kernel.stream_chat(make_request(tools=[_ECHO_TOOL]), make_rc()))

    assert any(ev.type == "error" and ev.code == "tool_call_markup" for ev in events)
    assert len(llm.requests) == 1


async def test_mixed_round_keeps_calls_and_redacts_text(harness):
    """既有结构化调用、正文又混着标记：调用照常执行，正文洗掉。"""
    mixed = [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text=_CLOSING_ONLY),
        StreamEvent(
            type="tool_call.done", call_id="call_1", name="echo", arguments={"text": "读"}
        ),
        StreamEvent(type="end", finish_reason="tool_calls"),
    ]
    llm = _ScriptedLLM([mixed, _script_final()])
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    runtime = _EchoRuntime()
    harness.provide(TOOL_RUNTIME_CAPABILITY, runtime, plugin_id="test.runtime")

    events = await collect(harness.kernel.stream_chat(make_request(tools=[_ECHO_TOOL]), make_rc()))

    assert not any(ev.type == "error" for ev in events)
    assert [call.name for call in runtime.calls] == ["echo"]
    assert not _has_markup(llm.requests[1].items)
    # 调用已经由结构化通道执行过：静默删标记，不插「已丢弃」占位——那句话
    # 进了历史会被模型当成新的标记形态照抄（线上 12-30 20:54 那一轮）。
    texts = [
        item.text()
        for item in llm.requests[1].items
        if item.type == "message" and item.role == "assistant"
    ]
    assert texts and all("已丢弃" not in text for text in texts)
    assert any("修正" in text for text in texts)


async def test_copied_placeholder_is_stripped_from_history(harness):
    """模型把「已丢弃」占位照抄进正文：入库前整句删掉，不能继续传染。"""
    copied = "先确认一下：［工具调用标记已丢弃：模型把调用写成了文本，本段未执行］ 继续看 shell.c。"
    first = [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text=copied),
        StreamEvent(
            type="tool_call.done", call_id="call_1", name="echo", arguments={"text": "读"}
        ),
        StreamEvent(type="end", finish_reason="tool_calls"),
    ]
    llm = _ScriptedLLM([first, _script_final()])
    harness.provide("llm_provider", llm, plugin_id="harness.fake_llm")
    harness.provide(TOOL_RUNTIME_CAPABILITY, _EchoRuntime(), plugin_id="test.runtime")

    await collect(harness.kernel.stream_chat(make_request(tools=[_ECHO_TOOL]), make_rc()))

    texts = [
        item.text()
        for item in llm.requests[1].items
        if item.type == "message" and item.role == "assistant"
    ]
    assert texts and all("已丢弃" not in text for text in texts)
    assert any("继续看 shell.c" in text for text in texts)

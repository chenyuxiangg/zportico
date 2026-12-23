"""契约测试：工具失败的结构化错误（判据 11）。

一次工具失败要带 `{ name, code }`：界面与日志按 `code` 判别失败原因，
不再解析错误文本。码表与 DSH 对齐（前 8 个），Portico 自己扩展两个
（参数不合 schema、工具执行抛异常）。

观测点：`ToolOutcome.error` 的码、`tool_result_item` 落进条目的 `vendor.error`。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from helpers import MODELS_YAML, collect, make_rc, make_request

from portico.kernel.harness import FakeLLMProvider, PluginHarness
from portico.kernel.plugins import PluginState
from portico.kernel.tooling import ToolCall, ToolSpec, close_dangling_calls, denied_item
from portico.kernel.types import Item, ToolDef

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "tool_runtime"


class ScriptedLLM(FakeLLMProvider):
    """每轮上游调用给一段不同的脚本（工具循环要跑好几轮）。"""

    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[list[Any]] = []
        self.rounds = 0

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        script = self.scripts[min(self.rounds, len(self.scripts) - 1)]
        self.rounds += 1
        for ev in script:
            yield ev.model_copy(deep=True)


async def _boot(tmp_path: Path) -> tuple[PluginHarness, Any]:
    models_path = tmp_path / "models.yaml"
    models_path.write_text(MODELS_YAML, encoding="utf-8")
    harness = PluginHarness(root=tmp_path)
    harness.kernel.config.models_file = models_path
    harness.fake_llm = ScriptedLLM()
    await harness.start()
    record = await harness.load(PLUGIN_DIR)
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


async def test_unregistered_tool_carries_unknown_tool_code(runtime):
    outcome = await runtime.execute(ToolCall(call_id="c1", name="ghost"), session_id="s1")
    assert outcome.error is not None
    assert outcome.error.code == "UNKNOWN_TOOL"
    assert outcome.error.name == "ghost"


async def test_invalid_arguments_carry_invalid_arguments_code(runtime):
    outcome = await runtime.execute(
        ToolCall(call_id="c1", name="echo", arguments={}), session_id="s1"
    )
    assert outcome.error is not None
    assert outcome.error.code == "INVALID_ARGUMENTS"
    assert "text 是必填项" in (outcome.error.reason or "")


async def test_rejected_approval_carries_approval_rejected_code(runtime):
    call = ToolCall(call_id="c1", name="read_text_file", arguments={"path": "a.md"})
    await runtime.decide(call, session_id="s1", request_id="req_1")
    runtime.decide_approval("c1", session_id="s1", decision="deny")

    outcome = await runtime.execute(call, session_id="s1")
    assert outcome.error is not None
    assert outcome.error.code == "APPROVAL_REJECTED"


async def test_expired_approval_carries_approval_unavailable_code(runtime):
    call = ToolCall(call_id="c1", name="read_text_file", arguments={"path": "a.md"})
    await runtime.decide(call, session_id="s1")
    runtime.close_approval("c1", session_id="s1")

    outcome = await runtime.execute(call, session_id="s1")
    assert outcome.error is not None
    assert outcome.error.code == "APPROVAL_UNAVAILABLE"


async def test_timeout_carries_tool_timeout_code(runtime):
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
    assert outcome.error is not None
    assert outcome.error.code == "TOOL_TIMEOUT"


async def test_provider_exception_carries_tool_failed_code_and_provider_code(runtime):
    class Boom:
        plugin_id = "tool.runtime"

        def tools(self) -> list[ToolSpec]:
            return [ToolSpec(name="boom", provider="tool.runtime")]

        async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
            del name, arguments, context
            raise ValueError("[invalid_args] 参数写错了")

    runtime._caps.provide("tool_provider", Boom(), priority=100)  # noqa: SLF001
    outcome = await runtime.execute(ToolCall(call_id="c1", name="boom"), session_id="s1")
    assert outcome.error is not None
    assert outcome.error.code == "TOOL_FAILED"
    # 工具自己的码不再只活在文本里。
    assert outcome.meta.get("provider_code") == "invalid_args"


def test_result_item_carries_the_structured_error():
    from portico.kernel.tooling import ToolFailure, ToolOutcome, tool_result_item

    item = tool_result_item(
        ToolOutcome(
            call_id="c1",
            name="bash",
            status="error",
            output="工具 bash 执行失败：炸了",
            error=ToolFailure(name="bash", code="TOOL_FAILED", reason="炸了"),
        )
    )
    assert item.vendor["status"] == "error"
    assert item.vendor["error"] == {"name": "bash", "code": "TOOL_FAILED", "reason": "炸了"}


def test_denied_item_defaults_to_approval_rejected():
    item = denied_item(ToolCall(call_id="c1", name="bash"), "用户拒绝")
    assert item.vendor["error"]["code"] == "APPROVAL_REJECTED"


def test_dangling_calls_default_to_aborted_before_dispatch():
    items: list[Item] = [
        Item(type="function_call", call_id="c1", name="bash"),
    ]
    closed, dangling = close_dangling_calls(items, reason="已取消")
    assert [c.call_id for c in dangling] == ["c1"]
    assert closed[-1].vendor["error"]["code"] == "ABORTED_BEFORE_DISPATCH"


async def test_pipeline_result_event_carries_the_structured_error(tmp_path: Path):
    """工具失败的事件帧带结构化错误（界面按 code 判别）。"""
    harness, _ = await _boot(tmp_path)
    try:
        llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
        from portico.kernel.types import StreamEvent, Usage

        llm.scripts = [  # type: ignore[attr-defined]
            [
                StreamEvent(type="start", model="fake-model", provider="fake"),
                StreamEvent(type="tool_call.delta", call_id="c1", name="echo", text="{}"),
                StreamEvent(
                    type="tool_call.done",
                    call_id="c1",
                    name="echo",
                    arguments={},  # 缺必填参数 → 执行时校验失败
                    raw={"requires_approval": False},
                ),
                StreamEvent(type="usage", usage=Usage(input_tokens=1, output_tokens=1)),
                StreamEvent(type="end", finish_reason="tool_calls"),
            ],
            # 看门狗移除后必须自己收尾：同一脚本重复返回工具调用会无限循环。
            [
                StreamEvent(type="start", model="fake-model", provider="fake"),
                StreamEvent(type="text.delta", index=0, text="工具报错了"),
                StreamEvent(type="usage", usage=Usage(input_tokens=1, output_tokens=1)),
                StreamEvent(type="end", finish_reason="stop"),
            ],
        ]

        req = make_request(conversation_id="s1", tools=[ToolDef(name="echo")])
        events = await collect(harness.kernel.stream_chat(req, make_rc()))
        results = [ev for ev in events if ev.type == "tool_result"]
        assert results, "应当有一条工具结果"
        assert results[0].error is not None
        assert results[0].error["code"] == "INVALID_ARGUMENTS"
        assert results[0].error["name"] == "echo"
    finally:
        await harness.stop()

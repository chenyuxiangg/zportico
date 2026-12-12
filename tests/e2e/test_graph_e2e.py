"""图模式 pipeline 级端到端测试：假 LLM 连续调用图控制工具，驱动整图跑通。

覆盖：pipeline 图模式分支（注入 graph 块 + 工具）→ 真实 tool.runtime 执行图工具
→ GraphRun 状态机推进 → 会话绑定持久化。
"""

from __future__ import annotations

from pathlib import Path

from helpers import collect, make_rc, make_request

from portico.kernel.graph import GRAPH_ENGINE_CAPABILITY, GraphDefinition
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.types import StreamEvent

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_TOOL_RUNTIME = REPO_ROOT / "plugins" / "tool_runtime"
PLUGIN_GRAPH = REPO_ROOT / "plugins" / "agent_graph"


class _RoundLLM(FakeLLMProvider):
    """按请求轮次回放不同脚本的假 LLM。"""

    def __init__(self, scripts: list[list[StreamEvent]]) -> None:
        super().__init__()
        self._scripts = list(scripts)

    async def stream(self, req):
        self.requests.append(req)
        script = self._scripts.pop(0) if self._scripts else [
            StreamEvent(type="text.delta", index=0, text="done"),
            StreamEvent(type="end", finish_reason="stop"),
        ]
        for event in script:
            yield event.model_copy(deep=True)


def _tool_script(calls: list[tuple[str, str, dict]]) -> list[StreamEvent]:
    events = [StreamEvent(type="start", model="fake", provider="fake")]
    for index, (call_id, name, arguments) in enumerate(calls):
        events.append(
            StreamEvent(
                type="tool_call.done",
                index=index,
                call_id=call_id,
                name=name,
                arguments=arguments,
            )
        )
    events.append(StreamEvent(type="end", finish_reason="tool_calls"))
    return events


def _scripts() -> list[list[StreamEvent]]:
    return [
        _tool_script(
            [
                ("c1", "graph_activate", {"node_id": "enter"}),
                ("c2", "graph_complete", {"node_id": "enter", "output": {}}),
            ]
        ),
        _tool_script(
            [
                ("c3", "graph_activate", {"node_id": "a"}),
                ("c4", "graph_complete", {"node_id": "a", "output": {"x": 1}}),
            ]
        ),
        _tool_script(
            [
                ("c5", "graph_activate", {"node_id": "end"}),
                ("c6", "graph_complete", {"node_id": "end", "output": {}}),
            ]
        ),
        [StreamEvent(type="text.delta", index=0, text="done"), StreamEvent(type="end", finish_reason="stop")],
    ]


def _graph_dict() -> dict:
    return {
        "id": "demo",
        "version": "1.0",
        "name": "demo",
        "review": {"enabled": False},
        "nodes": [
            {"id": "enter", "type": "enter"},
            {"id": "a", "type": "step", "step": "do a"},
            {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
        ],
        "edges": [
            {"id": "e1", "from": "enter", "to": "a"},
            {"id": "e2", "from": "a", "to": "end"},
        ],
    }


async def test_graph_mode_end_to_end(make_harness):
    harness = make_harness()
    harness.fake_llm = _RoundLLM(_scripts())
    await harness.start()
    try:
        await harness.load(PLUGIN_TOOL_RUNTIME)
        await harness.load(PLUGIN_GRAPH)
        engine = harness.kernel.capabilities.get(GRAPH_ENGINE_CAPABILITY)
        engine.register_model(GraphDefinition.model_validate(_graph_dict()))
        engine.bind("s1", "demo")

        events = await collect(
            harness.kernel.stream_chat(
                make_request(conversation_id="s1"), make_rc(conversation_id="s1")
            )
        )
        assert events[-1].type == "end"

        first = harness.fake_llm.requests[0]
        assert "graph" in {block.name for block in first.system_blocks}
        assert "graph_activate" in {tool.name for tool in first.tools}

        run = engine.run_for("s1")
        assert run is not None and run.is_complete()
        assert run.node_states["enter"].status.value == "Completed"
        assert run.node_states["a"].status.value == "Completed"
        assert run.node_states["end"].status.value == "Completed"
        assert run.status.value == "Completed"
    finally:
        await harness.stop()

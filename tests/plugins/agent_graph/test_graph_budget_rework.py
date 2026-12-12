"""agent.graph：返工（defer 闭环）+ 预算超限测试（P1）。"""

from __future__ import annotations

from portico.kernel.graph import GraphDefinition, NodeStatus
from portico.kernel.types import CanonicalRequest, StreamEvent, Usage


class _FakeRuntime:
    def __init__(self, text: str = '{"ok": true}') -> None:
        self.text = text

    async def stream_chat(self, req: CanonicalRequest, rc):
        yield StreamEvent(type="text.delta", index=0, text=self.text)
        yield StreamEvent(type="end", finish_reason="stop")


class _UsageRuntime:
    async def stream_chat(self, req: CanonicalRequest, rc):
        yield StreamEvent(type="text.delta", index=0, text="{}")
        yield StreamEvent(
            type="usage", usage=Usage(input_tokens=10, output_tokens=2)
        )
        yield StreamEvent(type="end", finish_reason="stop")


def _req(session_id: str = "s1") -> CanonicalRequest:
    return CanonicalRequest(id="r1", trace_id="t1", conversation_id=session_id, model="fake")


def _bind(service, graph_controller_cls, runtime, data: dict):
    service.register_model(GraphDefinition.model_validate(data))
    service.bind("s1", data["id"])
    controller = graph_controller_cls(service, runtime=runtime)
    controller.bind(_req())
    return controller


def _gate_graph() -> dict:
    return {
        "id": "gate",
        "version": "1.0",
        "name": "gate",
        "review": {"enabled": False},
        "nodes": [
            {"id": "enter", "type": "enter"},
            {"id": "a", "type": "step", "step": "a"},
            {"id": "b", "type": "step", "step": "b"},
            {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
        ],
        "edges": [
            {"from": "enter", "to": "a"},
            {
                "from": "a",
                "to": "b",
                "gate": {
                    "function": "check_output",
                    "params": {"path": "ok", "equals": True},
                },
                "on_gate_false": "defer",
            },
            {"from": "b", "to": "end"},
        ],
    }


async def _enter(controller) -> None:
    await controller.execute("graph_activate", {"node_id": "enter"}, context={"session_id": "s1"})
    await controller.execute(
        "graph_complete", {"node_id": "enter", "output": {}}, context={"session_id": "s1"}
    )


async def test_rework_resets_and_reruns(service, graph_controller_cls):
    runtime = _FakeRuntime(text='{"ok": true}')
    controller = _bind(service, graph_controller_cls, runtime, _gate_graph())
    await _enter(controller)
    await controller.execute("graph_activate", {"node_id": "a"}, context={"session_id": "s1"})
    await controller.execute(
        "graph_complete", {"node_id": "a", "output": {"ok": False}}, context={"session_id": "s1"}
    )
    assert service.run_for("s1").node_states["b"].status is NodeStatus.Pending

    await controller.execute("graph_rework", {"node_id": "a"}, context={"session_id": "s1"})
    after = service.run_for("s1")
    assert after.node_states["a"].status is NodeStatus.Ready

    await controller.execute("graph_dispatch", {"node_id": "a"}, context={"session_id": "s1"})
    final = service.run_for("s1")
    assert final.node_states["a"].status is NodeStatus.Completed
    assert final.node_states["b"].status is NodeStatus.Ready


async def test_budget_exceeded_fails_run(service, graph_controller_cls):
    data = _gate_graph()
    data["id"] = "budget"
    data["max_tokens"] = 5
    runtime = _UsageRuntime()
    controller = _bind(service, graph_controller_cls, runtime, data)
    await _enter(controller)
    result = await controller.execute("graph_dispatch", {"node_id": "a"}, context={"session_id": "s1"})
    assert result.value["status"] == "Crashed"
    run = service.run_for("s1")
    assert run.status.value == "Failed"
    assert run.node_states["a"].status is NodeStatus.Crashed
    assert "BUDGET_EXCEEDED" in (run.node_states["a"].error or "")
    assert run.usage.input_tokens == 10

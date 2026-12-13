"""agent.graph：子图递归 / 门控 defer / ask_user 测试（M4）。"""

from __future__ import annotations

from portico.kernel.graph import GraphDefinition, NodeStatus
from portico.kernel.types import CanonicalRequest, StreamEvent


class _FakeRuntime:
    def __init__(self, text: str = '{"ok": 1}') -> None:
        self.requests: list[CanonicalRequest] = []
        self.text = text

    async def stream_chat(self, req: CanonicalRequest, rc) -> object:
        self.requests.append(req)
        yield StreamEvent(type="text.delta", index=0, text=self.text)
        yield StreamEvent(type="end", finish_reason="stop")


def _req(session_id: str = "s1") -> CanonicalRequest:
    return CanonicalRequest(id="r1", trace_id="t1", conversation_id=session_id, model="fake")


def _bind(service, graph_controller_cls, runtime, data: dict, session_id: str = "s1"):
    service.register_model(GraphDefinition.model_validate(data))
    service.bind(session_id, data["id"])
    controller = graph_controller_cls(service, runtime=runtime)
    controller.bind(_req(session_id))
    return controller


def _child_graph() -> dict:
    return {
        "id": "child",
        "version": "1.0",
        "name": "child",
        "review": {"enabled": False},
        "nodes": [
            {"id": "enter", "type": "enter"},
            {"id": "c1", "type": "step", "step": "child step"},
            {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
        ],
        "edges": [
            {"from": "enter", "to": "c1"},
            {"from": "c1", "to": "end"},
        ],
    }


def _parent_with_subgraph() -> dict:
    return {
        "id": "parent",
        "version": "1.0",
        "name": "parent",
        "review": {"enabled": False},
        "nodes": [
            {"id": "enter", "type": "enter"},
            {"id": "sub", "type": "subgraph", "graph": "child"},
            {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
        ],
        "edges": [
            {"from": "enter", "to": "sub"},
            {"from": "sub", "to": "end"},
        ],
    }


async def test_subgraph_recursion(service, graph_controller_cls):
    service.register_model(GraphDefinition.model_validate(_child_graph()))
    runtime = _FakeRuntime(text='{"r": 1}')
    controller = _bind(service, graph_controller_cls, runtime, _parent_with_subgraph())
    await controller.execute("graph_activate", {"node_id": "enter"}, context={"session_id": "s1"})
    await controller.execute(
        "graph_complete", {"node_id": "enter", "output": {"q": 1}}, context={"session_id": "s1"}
    )
    result = await controller.execute("graph_dispatch", {"node_id": "sub"}, context={"session_id": "s1"})
    assert result.value["status"] == "Completed"
    assert result.value["output"] == {"r": 1}
    # 子图内部 c1 被派发一次（子会话 conversation_id 带父会话前缀）
    assert len(runtime.requests) == 1
    assert runtime.requests[0].conversation_id.startswith("s1/node/c1/")


def _gate_graph(on_gate_false: str) -> dict:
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
                "on_gate_false": on_gate_false,
            },
            {"from": "b", "to": "end"},
        ],
    }


async def _complete_a_with_fail(service, controller) -> None:
    await controller.execute("graph_activate", {"node_id": "enter"}, context={"session_id": "s1"})
    await controller.execute("graph_complete", {"node_id": "enter", "output": {}}, context={"session_id": "s1"})
    await controller.execute("graph_activate", {"node_id": "a"}, context={"session_id": "s1"})
    await controller.execute(
        "graph_complete", {"node_id": "a", "output": {"ok": False}}, context={"session_id": "s1"}
    )


async def test_gate_defer_keeps_pending(service, graph_controller_cls):
    runtime = _FakeRuntime()
    controller = _bind(service, graph_controller_cls, runtime, _gate_graph("defer"))
    await _complete_a_with_fail(service, controller)
    run = service.run_for("s1")
    assert run.node_states["b"].status is NodeStatus.Pending


async def test_gate_settle_cascades(service, graph_controller_cls):
    runtime = _FakeRuntime()
    controller = _bind(service, graph_controller_cls, runtime, _gate_graph("settle"))
    await _complete_a_with_fail(service, controller)
    run = service.run_for("s1")
    assert run.node_states["b"].status is NodeStatus.Skipped
    assert run.node_states["end"].status is NodeStatus.Skipped
    assert run.status.value == "Completed"


async def test_ask_user(service, graph_controller_cls):
    runtime = _FakeRuntime()
    controller = _bind(
        service,
        graph_controller_cls,
        runtime,
        {
            "id": "demo",
            "version": "1.0",
            "name": "demo",
            "review": {"enabled": False},
            "nodes": [
                {"id": "enter", "type": "enter"},
                {"id": "a", "type": "step", "step": "a"},
                {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
            ],
            "edges": [
                {"from": "enter", "to": "a"},
                {"from": "a", "to": "end"},
            ],
        },
    )
    await controller.execute("graph_activate", {"node_id": "enter"}, context={"session_id": "s1"})
    await controller.execute(
        "graph_complete", {"node_id": "enter", "output": {}}, context={"session_id": "s1"}
    )
    result = await controller.execute(
        "graph_ask_user",
        {"node_id": "a", "question": "确认需求？"},
        context={"session_id": "s1"},
    )
    assert result.value["status"] == "WaitingHuman"
    assert service.run_for("s1").node_states["a"].status is NodeStatus.WaitingHuman

    decided = controller.decide_human("s1", "a", approved=True, answer="确认")
    assert decided["status"] == "Completed"
    run = service.run_for("s1")
    assert run.node_states["a"].output == {"answer": "确认"}
    assert run.node_states["end"].status is NodeStatus.Ready

"""agent.graph：并发派发 + 节点超时测试（P1）。"""

from __future__ import annotations

import asyncio

from portico.kernel.graph import GraphDefinition, NodeStatus
from portico.kernel.types import CanonicalRequest, StreamEvent


class _BarrierRuntime:
    """两个并发调用都到达后一起放行（证明并发，而非串行）。"""

    def __init__(self) -> None:
        self.arrived = 0
        self.event = asyncio.Event()

    async def stream_chat(self, req: CanonicalRequest, rc):
        self.arrived += 1
        if self.arrived >= 2:
            self.event.set()
        await asyncio.wait_for(self.event.wait(), timeout=1.0)
        yield StreamEvent(type="text.delta", index=0, text="{}")
        yield StreamEvent(type="end", finish_reason="stop")


class _SlowRuntime:
    async def stream_chat(self, req: CanonicalRequest, rc):
        await asyncio.sleep(0.2)
        yield StreamEvent(type="text.delta", index=0, text="{}")
        yield StreamEvent(type="end", finish_reason="stop")


def _req(session_id: str = "s1") -> CanonicalRequest:
    return CanonicalRequest(id="r1", trace_id="t1", conversation_id=session_id, model="fake")


def _bind(service, graph_controller_cls, runtime, data: dict):
    service.register_model(GraphDefinition.model_validate(data))
    service.bind("s1", data["id"])
    controller = graph_controller_cls(service, runtime=runtime)
    controller.bind(_req())
    return controller


def _parallel_graph() -> dict:
    return {
        "id": "par",
        "version": "1.0",
        "name": "par",
        "review": {"enabled": False},
        "nodes": [
            {"id": "enter", "type": "enter"},
            {"id": "a", "type": "step", "step": "a"},
            {"id": "b", "type": "step", "step": "b"},
            {"id": "end", "type": "end", "inputs": [{"port": "x"}, {"port": "y"}]},
        ],
        "edges": [
            {"from": "enter", "to": "a"},
            {"from": "enter", "to": "b"},
            {"from": "a", "to": "end", "to_port": "x"},
            {"from": "b", "to": "end", "to_port": "y"},
        ],
    }


async def test_advance_dispatches_concurrently(service, graph_controller_cls):
    runtime = _BarrierRuntime()
    controller = _bind(service, graph_controller_cls, runtime, _parallel_graph())
    await controller.execute("graph_activate", {"node_id": "enter"}, context={"session_id": "s1"})
    await controller.execute(
        "graph_complete", {"node_id": "enter", "output": {}}, context={"session_id": "s1"}
    )
    result = await controller.execute("graph_advance", {}, context={"session_id": "s1"})
    assert runtime.arrived == 2
    statuses = {item["node_id"]: item["status"] for item in result.value["dispatched"]}
    assert statuses == {"a": "Completed", "b": "Completed"}


def _timeout_graph() -> dict:
    return {
        "id": "slow",
        "version": "1.0",
        "name": "slow",
        "review": {"enabled": False},
        "nodes": [
            {"id": "enter", "type": "enter"},
            {"id": "a", "type": "step", "step": "a", "timeout_ms": 50},
            {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
        ],
        "edges": [
            {"from": "enter", "to": "a"},
            {"from": "a", "to": "end"},
        ],
    }


async def test_node_timeout_marks_timed_out(service, graph_controller_cls):
    runtime = _SlowRuntime()
    controller = _bind(service, graph_controller_cls, runtime, _timeout_graph())
    await controller.execute("graph_activate", {"node_id": "enter"}, context={"session_id": "s1"})
    await controller.execute(
        "graph_complete", {"node_id": "enter", "output": {}}, context={"session_id": "s1"}
    )
    result = await controller.execute("graph_dispatch", {"node_id": "a"}, context={"session_id": "s1"})
    assert result.value["status"] == "TimedOut"
    run = service.run_for("s1")
    assert run.node_states["a"].status is NodeStatus.TimedOut
    assert run.status.value == "Failed"

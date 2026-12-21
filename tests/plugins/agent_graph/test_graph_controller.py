"""agent.graph：主 Agent 图控制器测试（M2）。"""

from __future__ import annotations

import pytest

from portico.kernel.graph import GraphDefinition, GraphRunError, NodeStatus
from portico.kernel.types import CanonicalRequest


def graph_dict() -> dict:
    return {
        "id": "demo",
        "version": "1.0",
        "name": "demo",
        "review": {"enabled": False},
        "nodes": [
            {"id": "enter", "type": "enter"},
            {"id": "a", "type": "step", "step": "do a"},
            {"id": "b", "type": "step", "step": "do b"},
            {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
        ],
        "edges": [
            {"id": "e1", "from": "enter", "to": "a"},
            {"id": "e2", "from": "a", "to": "b"},
            {"id": "e3", "from": "b", "to": "end"},
        ],
    }


def _req(session_id: str = "s1") -> CanonicalRequest:
    return CanonicalRequest(id="r1", trace_id="t1", conversation_id=session_id, model="fake")


def _bound(service, graph_controller_cls):
    service.register_model(GraphDefinition.model_validate(graph_dict()))
    service.bind("s1", "demo")
    controller = graph_controller_cls(service)
    controller.bind(_req())
    return controller


def test_bind_unbound_returns_none(service, graph_controller_cls):
    controller = graph_controller_cls(service)
    assert controller.bind(_req("nope")) is None


def test_prepare_injects_block_and_tools(service, graph_controller_cls):
    controller = _bound(service, graph_controller_cls)
    run = controller.bind(_req())
    bound = controller.prepare(_req(), run)
    assert "graph" in {block.name for block in bound.system_blocks}
    tool_names = {tool.name for tool in bound.tools}
    assert "graph_activate" in tool_names
    assert "graph_complete" in tool_names
    assert "graph_write_edge" in tool_names


async def test_activate_and_complete_persist(service, graph_controller_cls):
    controller = _bound(service, graph_controller_cls)
    activated = await controller.execute(
        "graph_activate", {"node_id": "enter"}, context={"session_id": "s1"}
    )
    assert activated.value["status"] == "Running"
    completed = await controller.execute(
        "graph_complete",
        {"node_id": "enter", "output": {"x": 1}},
        context={"session_id": "s1"},
    )
    assert completed.value["status"] == "Completed"
    assert "a" in completed.value["ready_next"]
    recovered = service.run_for("s1")
    assert recovered.node_states["enter"].status is NodeStatus.Completed


async def test_illegal_activate_raises(service, graph_controller_cls):
    controller = _bound(service, graph_controller_cls)
    with pytest.raises(GraphRunError):
        await controller.execute(
            "graph_activate", {"node_id": "a"}, context={"session_id": "s1"}
        )


async def test_full_linear_run(service, graph_controller_cls):
    controller = _bound(service, graph_controller_cls)
    steps = ("enter", "a", "b", "end")
    for index, node in enumerate(steps):
        await controller.execute(
            "graph_activate", {"node_id": node}, context={"session_id": "s1"}
        )
        payload = {"step": index} if node != "end" else {"done": True}
        await controller.execute(
            "graph_complete",
            {"node_id": node, "output": payload},
            context={"session_id": "s1"},
        )
    recovered = service.run_for("s1")
    assert recovered.is_complete()
    assert recovered.status.value == "Completed"


async def test_write_edge_marks_ready(service, graph_controller_cls):
    controller = _bound(service, graph_controller_cls)
    await controller.execute(
        "graph_write_edge",
        {"edge_id": "e1", "data": {"injected": True}},
        context={"session_id": "s1"},
    )
    recovered = service.run_for("s1")
    assert recovered.node_states["a"].status is NodeStatus.Ready


async def test_skip_cascades(service, graph_controller_cls):
    controller = _bound(service, graph_controller_cls)
    await controller.execute(
        "graph_activate", {"node_id": "enter"}, context={"session_id": "s1"}
    )
    await controller.execute(
        "graph_complete", {"node_id": "enter", "output": {}}, context={"session_id": "s1"}
    )
    await controller.execute(
        "graph_skip", {"node_id": "a", "reason": "manual"}, context={"session_id": "s1"}
    )
    recovered = service.run_for("s1")
    assert recovered.node_states["b"].status is NodeStatus.Skipped
    assert recovered.node_states["end"].status is NodeStatus.Skipped


async def test_human_decision_resumes(service, graph_controller_cls):
    controller = _bound(service, graph_controller_cls)
    await controller.execute(
        "graph_activate", {"node_id": "enter"}, context={"session_id": "s1"}
    )
    await controller.execute(
        "graph_complete", {"node_id": "enter", "output": {}}, context={"session_id": "s1"}
    )
    await controller.execute(
        "graph_human", {"node_id": "a"}, context={"session_id": "s1"}
    )
    assert service.run_for("s1").node_states["a"].status is NodeStatus.WaitingHuman
    result = controller.decide_human("s1", "a", approved=True)
    assert result["status"] == "Completed"
    recovered = service.run_for("s1")
    assert recovered.node_states["a"].status is NodeStatus.Completed
    assert recovered.node_states["b"].status is NodeStatus.Ready


def test_graph_human_is_not_approval_gated(graph_controller_cls):
    """graph_human 不再走工具审批。

    它要的是「这个节点等人工结论」，不是「准不准执行这条命令」。挂在审批上会让
    同一个决策点两下：先批准工具、再决定节点——第一下对用户没有决策含义。
    """
    controller = graph_controller_cls.__new__(graph_controller_cls)
    specs = {spec.name: spec for spec in controller.tools()}
    assert specs["graph_human"].requires_approval is False
    # 隔壁的 graph_write_edge 是真要改图，审批仍然留着。
    assert specs["graph_write_edge"].requires_approval is True


async def test_graph_human_suspends_node_without_approval(service, graph_controller_cls):
    """执行 graph_human 直接把节点推进 WaitingHuman，不需要任何审批记录。"""
    controller = _bound(service, graph_controller_cls)
    await controller.execute(
        "graph_activate", {"node_id": "enter"}, context={"session_id": "s1"}
    )
    await controller.execute(
        "graph_complete", {"node_id": "enter", "output": {}}, context={"session_id": "s1"}
    )
    result = await controller.execute(
        "graph_human", {"node_id": "a"}, context={"session_id": "s1"}
    )
    assert result.meta["run_status"]
    assert service.run_for("s1").node_states["a"].status is NodeStatus.WaitingHuman

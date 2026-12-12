"""kernel/graph 边界单测（M0）。

覆盖：状态机迁移矩阵、门控求值（I7）、DSL 解析、loader 校验、编译与复盘注入、
边投递/就绪、GraphRun 控制原语（含 fail/recover/skip 级联）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from portico.kernel.graph import (
    CODE_ID_CONFLICT,
    CODE_NOT_FOUND,
    CODE_REFERENCE_CYCLE,
    CODE_RESERVED_ID,
    EdgeState,
    GateDefinition,
    GateFunction,
    GraphDefinition,
    GraphLoadError,
    GraphRun,
    GraphRunError,
    NodeStatus,
    NodeType,
    RunStatus,
    can_transition,
    canonical_json,
    discover_graph_paths,
    evaluate_gate,
    graph_hash_of,
    is_active,
    is_run_terminal,
    is_terminal,
    load_graph,
    node_input,
    node_ready,
    publish,
    resolve_subgraph_depth,
    validate,
)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def make_graph(
    *,
    graph_id: str = "demo",
    review: bool = False,
    failure_policy: str | None = None,
    nodes: list[dict] | None = None,
    edges: list[dict] | None = None,
) -> dict:
    data: dict = {
        "id": graph_id,
        "version": "1.0",
        "name": "demo",
        "review": {"enabled": review},
        "nodes": nodes
        if nodes is not None
        else [
            {"id": "enter", "type": "enter"},
            {"id": "a", "type": "step", "step": "do a"},
            {"id": "b", "type": "step", "step": "do b"},
            {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
        ],
        "edges": edges
        if edges is not None
        else [
            {"id": "e1", "from": "enter", "to": "a"},
            {"id": "e2", "from": "a", "to": "b"},
            {"id": "e3", "from": "b", "to": "end"},
        ],
    }
    if failure_policy is not None:
        data["failure_policy"] = failure_policy
    return data


def load_errors(data: dict) -> list[str]:
    with pytest.raises(GraphLoadError) as exc:
        load_graph(data)
    return exc.value.errors


def edge_states_for(compiled) -> dict[int, EdgeState]:
    return {index: EdgeState(index) for index in range(len(compiled.edges))}


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------


def test_terminal_and_active_sets():
    for status in (
        NodeStatus.Completed,
        NodeStatus.Crashed,
        NodeStatus.TimedOut,
        NodeStatus.Cancelled,
        NodeStatus.Skipped,
    ):
        assert is_terminal(status)
        assert not is_active(status)
    for status in (
        NodeStatus.Pending,
        NodeStatus.Ready,
        NodeStatus.Running,
        NodeStatus.WaitingHuman,
    ):
        assert is_active(status)
        assert not is_terminal(status)


def test_transition_matrix():
    assert can_transition(NodeStatus.Pending, NodeStatus.Ready)
    assert can_transition(NodeStatus.Ready, NodeStatus.Running)
    assert can_transition(NodeStatus.Running, NodeStatus.Completed)
    assert can_transition(NodeStatus.Running, NodeStatus.Crashed)
    assert can_transition(NodeStatus.WaitingHuman, NodeStatus.Completed)
    assert not can_transition(NodeStatus.Completed, NodeStatus.Running)
    assert not can_transition(NodeStatus.Running, NodeStatus.Ready)
    # recover 模式额外允许重试
    assert can_transition(NodeStatus.Running, NodeStatus.Ready, recover=True)


def test_run_terminal():
    assert is_run_terminal(RunStatus.Completed)
    assert is_run_terminal(RunStatus.Failed)
    assert is_run_terminal(RunStatus.Cancelled)
    assert not is_run_terminal(RunStatus.Running)
    assert not is_run_terminal(RunStatus.Paused)


# ---------------------------------------------------------------------------
# gate
# ---------------------------------------------------------------------------


def gate(function: GateFunction, **params) -> GateDefinition:
    return GateDefinition(function=function, params=params)


def test_check_output_equals():
    evaluation = evaluate_gate(gate(GateFunction.check_output, path="x", equals=1), {"x": 1})
    assert evaluation.passed
    assert evaluation.verdict == 1
    assert not evaluate_gate(gate(GateFunction.check_output, path="x", equals=1), {"x": 2}).passed


def test_check_output_missing_path_is_branch_not_error():
    evaluation = evaluate_gate(gate(GateFunction.check_output, path="x", equals=1), {})
    assert not evaluation.passed
    assert evaluation.error is None


def test_check_output_in_and_exists():
    in_gate = GateDefinition(
        function=GateFunction.check_output, params={"path": "x", "in": [1, 2]}
    )
    assert evaluate_gate(in_gate, {"x": 2}).passed
    assert not evaluate_gate(in_gate, {"x": 3}).passed
    exists_gate = GateDefinition(
        function=GateFunction.check_output, params={"path": "x", "exists": True}
    )
    assert evaluate_gate(exists_gate, {"x": None}).passed
    assert not evaluate_gate(exists_gate, {}).passed


def test_compare_operators():
    def cmp(op: str, value: object, output: dict) -> bool:
        return evaluate_gate(
            GateDefinition(function=GateFunction.compare, params={"path": "n", "op": op, "value": value}),
            output,
        ).passed

    assert cmp("eq", 1, {"n": 1})
    assert cmp("ne", 1, {"n": 2})
    assert cmp("gt", 1, {"n": 2})
    assert cmp("gte", 2, {"n": 2})
    assert cmp("lt", 3, {"n": 2})
    assert cmp("lte", 2, {"n": 2})
    assert cmp("in", [1, 2], {"n": 2})
    assert cmp("not_in", [1, 2], {"n": 3})
    assert not cmp("gt", 5, {"n": 2})


def test_compare_type_error_no_raise():
    evaluation = evaluate_gate(
        GateDefinition(function=GateFunction.compare, params={"path": "n", "op": "gt", "value": "x"}),
        {"n": 1},
    )
    assert not evaluation.passed
    assert evaluation.error is not None


def test_manual():
    assert not evaluate_gate(gate(GateFunction.manual), {}).passed
    assert evaluate_gate(gate(GateFunction.manual, default=True), {}).passed
    assert not evaluate_gate(gate(GateFunction.manual, default=False), {}).passed


def test_gate_invalid_params_never_raise():
    for function in (GateFunction.check_output, GateFunction.compare):
        evaluation = evaluate_gate(GateDefinition(function=function, params={}), {"a": 1})
        assert not evaluation.passed
        assert evaluation.error is not None


def test_gate_none_passes():
    assert evaluate_gate(None, {"x": 1}).passed


# ---------------------------------------------------------------------------
# dsl
# ---------------------------------------------------------------------------


def test_dsl_parse_alias_and_defaults():
    definition = GraphDefinition.model_validate(make_graph(review=False))
    assert definition.id == "demo"
    edge = definition.edges[0]
    assert edge.from_node == "enter"
    assert edge.to_node == "a"
    node = definition.node_map()["a"]
    assert node.type is NodeType.step
    assert node.dispatch.value == "subagent"
    assert node.trigger.value == "all"
    assert node.side_effect.value == "none"
    assert node.max_attempts == 1
    assert definition.failure_policy.value == "fail"
    assert definition.review.enabled is False


def test_dsl_dump_by_alias():
    definition = GraphDefinition.model_validate(make_graph(review=False))
    data = definition.model_dump(by_alias=True)
    assert data["edges"][0]["from"] == "enter"
    assert "from_node" not in data["edges"][0]
    end_node = next(node for node in data["nodes"] if node["id"] == "end")
    assert end_node["inputs"][0]["port"] == "in"


def test_dsl_max_attempts_ge_1():
    data = make_graph(review=False)
    data["nodes"][1]["max_attempts"] = 0
    with pytest.raises(ValidationError):
        GraphDefinition.model_validate(data)


# ---------------------------------------------------------------------------
# loader
# ---------------------------------------------------------------------------


def test_load_valid_graph():
    compiled = load_graph(make_graph())
    assert compiled.graph_id == "demo"
    assert compiled.node_count() == 4  # enter, a, b, end
    assert compiled.edge_count() == 3


def test_graph_hash_deterministic():
    assert load_graph(make_graph()).graph_hash == load_graph(make_graph()).graph_hash
    assert load_graph(make_graph()).graph_hash != load_graph(make_graph(graph_id="other")).graph_hash


def test_version_rejected():
    data = make_graph()
    data["version"] = "9.9"
    assert any("version" in error for error in load_errors(data))


def test_duplicate_node_id_rejected():
    data = make_graph()
    data["nodes"].append({"id": "a", "type": "step", "step": "dup"})
    assert any("重复" in error for error in load_errors(data))


def test_edge_reference_missing_rejected():
    data = make_graph()
    data["edges"][1]["to"] = "ghost"
    assert any("ghost" in error for error in load_errors(data))


def test_to_port_not_declared_rejected():
    data = make_graph()
    data["edges"][0]["to_port"] = "nope"
    assert any("nope" in error for error in load_errors(data))


def test_duplicate_edge_rejected():
    data = make_graph()
    data["edges"].append({"from": "enter", "to": "a"})
    assert any("重复" in error for error in load_errors(data))


def test_cycle_rejected():
    nodes = [
        {"id": "enter", "type": "enter"},
        {
            "id": "a",
            "type": "step",
            "step": "a",
            "inputs": [{"port": "in"}, {"port": "loop", "required": False}],
        },
        {"id": "b", "type": "step", "step": "b"},
        {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
    ]
    edges = [
        {"from": "enter", "to": "a"},
        {"from": "a", "to": "b"},
        {"from": "b", "to": "a", "to_port": "loop"},
        {"from": "b", "to": "end"},
    ]
    data = make_graph(nodes=nodes, edges=edges)
    assert any("环" in error for error in load_errors(data))


def test_reserved_id_rejected():
    data = make_graph()
    data["nodes"].append({"id": "__review__", "type": "step", "step": "x"})
    errors = load_errors(data)
    assert any(CODE_RESERVED_ID in error for error in errors)


def test_id_naming_rejected():
    data = make_graph()
    data["id"] = "Bad-ID"
    assert any("非法" in error for error in load_errors(data))


def test_complete_graph_invariants():
    data = make_graph()
    data["nodes"] = [node for node in data["nodes"] if node["id"] != "end"]
    data["edges"] = [edge for edge in data["edges"] if edge["to"] != "end"]
    errors = load_errors(data)
    assert any("end" in error for error in errors)


def test_required_port_coverage_rejected():
    nodes = [
        {"id": "enter", "type": "enter"},
        {"id": "a", "type": "step", "step": "a", "inputs": [{"port": "in"}, {"port": "extra"}]},
        {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
    ]
    edges = [{"from": "enter", "to": "a"}, {"from": "a", "to": "end"}]
    data = make_graph(nodes=nodes, edges=edges)
    assert any("extra" in error for error in load_errors(data))


def test_validate_returns_empty_for_valid():
    assert validate(GraphDefinition.model_validate(make_graph())) == []


def test_canonical_json_and_hash_helpers():
    definition = GraphDefinition.model_validate(make_graph())
    payload = canonical_json(definition)
    assert '"id":"demo"' in payload
    assert graph_hash_of(definition) == load_graph(make_graph()).graph_hash


def test_discover_graph_paths_and_id_conflict(tmp_path: Path):
    (tmp_path / "a.json").write_text(json.dumps(make_graph()), encoding="utf-8")
    catalog = discover_graph_paths([str(tmp_path)])
    assert "demo" in catalog

    (tmp_path / "b.json").write_text(json.dumps(make_graph()), encoding="utf-8")
    with pytest.raises(GraphLoadError) as exc:
        discover_graph_paths([str(tmp_path)])
    assert any(CODE_ID_CONFLICT in error for error in exc.value.errors)


def _subgraph_graph(graph_id: str, ref: str) -> GraphDefinition:
    return GraphDefinition.model_validate(
        {
            "id": graph_id,
            "version": "1.0",
            "name": graph_id,
            "nodes": [
                {"id": "enter", "type": "enter"},
                {"id": "sub", "type": "subgraph", "graph": ref},
                {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
            ],
            "edges": [
                {"from": "enter", "to": "sub"},
                {"from": "sub", "to": "end"},
            ],
        }
    )


def test_subgraph_not_found():
    parent = _subgraph_graph("parent", "missing")
    errors = resolve_subgraph_depth(parent, {"parent": parent})
    assert any(CODE_NOT_FOUND in error for error in errors)


def test_subgraph_cycle():
    parent = _subgraph_graph("parent", "child")
    child = _subgraph_graph("child", "parent")
    errors = resolve_subgraph_depth(parent, {"parent": parent, "child": child})
    assert any(CODE_REFERENCE_CYCLE in error for error in errors)


def test_subgraph_depth_exceeded():
    catalog: dict[str, GraphDefinition] = {}
    for index in range(6):
        catalog[f"g{index}"] = _subgraph_graph(f"g{index}", f"g{index + 1}" if index < 5 else "g0")
    errors = resolve_subgraph_depth(catalog["g0"], catalog)
    assert any("GRAPH_DEPTH_EXCEEDED" in error for error in errors)


def test_subgraph_resolution_ok():
    parent = _subgraph_graph("parent", "child")
    child = _subgraph_graph("child", "leaf")
    leaf = make_graph(graph_id="leaf")
    catalog = {
        "parent": parent,
        "child": child,
        "leaf": GraphDefinition.model_validate(leaf),
    }
    assert resolve_subgraph_depth(parent, catalog) == []


# ---------------------------------------------------------------------------
# compile
# ---------------------------------------------------------------------------


def test_edge_index_build():
    compiled = load_graph(make_graph(review=False))
    assert compiled.edge_index.outgoing_edges("enter") == [0]
    assert compiled.edge_index.incoming_edges("a") == [0]
    assert compiled.edge_index.incoming_edge("a", "in") == 0
    assert compiled.edge_index.incoming_edge("a", "missing") is None


def test_review_injected_before_end():
    compiled = load_graph(make_graph(review=True))
    assert compiled.review_node == "__review__"
    review = compiled.nodes["__review__"]
    assert review.synthetic and review.fan_in
    # b → end 被重接到 b → __review__
    review_in = compiled.edge_index.incoming_edges("__review__")
    assert len(review_in) == 1
    assert compiled.edges[review_in[0]].from_node == "b"
    # __review__ → end
    end_in = compiled.edge_index.incoming_edges("end")
    assert len(end_in) == 1
    assert compiled.edges[end_in[0]].from_node == "__review__"
    # 复盘节点在 end 之前
    assert compiled.node_order.index("__review__") < compiled.node_order.index("end")


def test_review_disabled():
    compiled = load_graph(make_graph(review=False))
    assert compiled.review_node is None
    assert "__review__" not in compiled.nodes


def test_enter_end_normalization():
    compiled = load_graph(make_graph(review=False))
    assert compiled.nodes["enter"].inputs == []
    assert compiled.nodes["end"].outputs == []


# ---------------------------------------------------------------------------
# flow
# ---------------------------------------------------------------------------


def test_publish_and_node_input():
    compiled = load_graph(make_graph(review=False))
    edge_states = edge_states_for(compiled)
    assert node_ready(compiled, "enter", edge_states)
    deliveries = publish(compiled, "enter", {"x": 1}, edge_states)
    assert len(deliveries) == 1
    assert node_ready(compiled, "a", edge_states)
    assert node_input(compiled, "a", edge_states) == {"in": {"x": 1}}


def test_gate_false_blocks_delivery():
    data = make_graph(review=False)
    data["edges"][0]["gate"] = {
        "function": "check_output",
        "params": {"path": "ok", "equals": True},
    }
    compiled = load_graph(data)
    edge_states = edge_states_for(compiled)
    assert publish(compiled, "enter", {"ok": False}, edge_states) == []
    assert not node_ready(compiled, "a", edge_states)


def test_fan_in_aggregation():
    compiled = load_graph(make_graph(review=True))
    edge_states = edge_states_for(compiled)
    # enter → a；把 a 完成送到 review 的入边需要真实流转，这里显式写边验证聚合形状
    idx = compiled.edge_index.incoming_edge("__review__", "in")
    assert idx is not None
    edge_states[idx].data = {"y": 2}
    edge_states[idx].delivered = True
    assert node_input(compiled, "__review__", edge_states) == {"in": [{"y": 2}]}


def test_trigger_any():
    data = make_graph(
        review=False,
        nodes=[
            {"id": "enter", "type": "enter"},
            {"id": "a", "type": "step", "step": "a"},
            {
                "id": "b",
                "type": "step",
                "step": "b",
                "trigger": "any",
                "inputs": [{"port": "x"}, {"port": "y"}],
            },
            {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
        ],
        edges=[
            {"from": "enter", "to": "a"},
            {"from": "enter", "to": "b", "to_port": "x"},
            {"from": "a", "to": "b", "to_port": "y"},
            {"from": "b", "to": "end"},
        ],
    )
    compiled = load_graph(data)
    run = GraphRun(compiled)
    run.activate("enter")
    run.complete("enter", {})
    assert run.node_states["b"].status is NodeStatus.Ready


# ---------------------------------------------------------------------------
# engine
# ---------------------------------------------------------------------------


def test_full_run_completes():
    compiled = load_graph(make_graph(review=False))
    run = GraphRun(compiled)
    assert run.node_states["enter"].status is NodeStatus.Ready
    run.activate("enter")
    run.complete("enter", {"x": 1})
    assert run.node_states["a"].status is NodeStatus.Ready
    run.activate("a")
    run.complete("a", {"y": 2})
    run.activate("b")
    run.complete("b", {"z": 3})
    run.activate("end")
    run.complete("end", {})
    assert run.is_complete()
    assert run.status is RunStatus.Completed


def test_illegal_activate_raises():
    compiled = load_graph(make_graph(review=False))
    run = GraphRun(compiled)
    with pytest.raises(GraphRunError):
        run.activate("a")  # Pending，未就绪


def test_fail_policy_cold_failure():
    compiled = load_graph(make_graph(review=False))
    run = GraphRun(compiled)
    run.activate("enter")
    run.complete("enter", {})
    run.activate("a")
    run.fail("a", "boom")
    assert run.node_states["a"].status is NodeStatus.Crashed
    assert run.status is RunStatus.Failed


def test_recover_retry_then_cascade():
    data = make_graph(review=False, failure_policy="recover")
    data["nodes"][1]["max_attempts"] = 2
    compiled = load_graph(data)
    run = GraphRun(compiled)
    run.activate("enter")
    run.complete("enter", {})
    run.activate("a")  # attempt 1
    run.fail("a", "boom")
    assert run.node_states["a"].status is NodeStatus.Ready
    run.activate("a")  # attempt 2
    run.fail("a", "boom")
    assert run.node_states["a"].status is NodeStatus.Crashed
    assert run.node_states["b"].status is NodeStatus.Skipped
    assert run.node_states["end"].status is NodeStatus.Skipped
    assert run.status is RunStatus.Failed


def test_skip_cascades():
    compiled = load_graph(make_graph(review=False))
    run = GraphRun(compiled)
    run.activate("enter")
    run.complete("enter", {})
    run.skip("a", "manual")
    assert run.node_states["b"].status is NodeStatus.Skipped
    assert run.node_states["end"].status is NodeStatus.Skipped
    assert run.status is RunStatus.Completed


def test_write_edge_marks_ready():
    compiled = load_graph(make_graph(review=False))
    run = GraphRun(compiled)
    run.write_edge("e1", {"x": 1})
    assert run.node_states["a"].status is NodeStatus.Ready


def test_snapshot_shape():
    compiled = load_graph(make_graph(review=False))
    run = GraphRun(compiled)
    snapshot = run.snapshot()
    assert snapshot["graph_id"] == "demo"
    assert snapshot["run_status"] == "Running"
    assert snapshot["nodes"]["enter"]["status"] == "Ready"
    assert "e1" in snapshot["edges"]

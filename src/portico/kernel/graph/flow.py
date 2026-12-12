"""边数据流 / 投递（移植自 zgraph `run.rs` 的发布-门控-投递概念）。

语义基准：`docs/design/zportico-with-graph.html` §5.5 / §7。

- 静态：`CompiledEdge`（谁连谁、连到哪个端口、门怎么判）。
- 运行时：`EdgeState`（数据槽 + 是否投递 + 门控判定值）。
- `publish`：源节点产出 → 每条出边 gate 求值 → 通过的边写槽并投递。
- `node_ready` / `node_input`：就绪判定与入边聚合（含 `fan_in` 复盘节点）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .compile import CompiledGraph
from .dsl import Trigger
from .gate import evaluate_gate


@dataclass
class EdgeState:
    """一条边的运行时数据槽。"""

    edge_index: int
    data: Any = None
    delivered: bool = False
    #: 该边是否已结算（无论是否投递）；供门控失败策略判断。
    settled: bool = False
    verdict: Any = None
    delivered_at: str | None = None


@dataclass
class Delivery:
    """一次投递：源节点产出沿一条出边送进目标入边槽。"""

    edge_index: int
    edge_id: str
    from_node: str
    to_node: str
    to_port: str
    value: Any


def publish(
    graph: CompiledGraph,
    node_id: str,
    output: Any,
    edge_states: dict[int, EdgeState],
) -> list[Delivery]:
    """源节点产出 → 门控 → 投递；返回本次成功投递的列表。"""
    deliveries: list[Delivery] = []
    for index in graph.edge_index.outgoing_edges(node_id):
        edge = graph.edges[index]
        evaluation = evaluate_gate(edge.gate, output, index)
        state = edge_states[index]
        state.verdict = evaluation.verdict
        state.settled = True
        if not evaluation.passed:
            continue
        state.data = output
        state.delivered = True
        state.delivered_at = _now()
        deliveries.append(
            Delivery(
                edge_index=index,
                edge_id=edge.id,
                from_node=edge.from_node,
                to_node=edge.to_node,
                to_port=edge.to_port,
                value=output,
            )
        )
    return deliveries


def node_ready(
    graph: CompiledGraph,
    node_id: str,
    edge_states: dict[int, EdgeState],
) -> bool:
    """输入是否就绪：fan_in 需全部入边；普通节点按 required 端口 + trigger。"""
    node = graph.nodes[node_id]
    incoming = graph.edge_index.incoming_edges(node_id)
    if node.fan_in:
        return all(edge_states[index].delivered for index in incoming)
    delivered_ports = {
        graph.edges[index].to_port for index in incoming if edge_states[index].delivered
    }
    required_ports = [port.name for port in node.inputs if port.required]
    if node.trigger is Trigger.any:
        return any(port in delivered_ports for port in required_ports)
    return all(port in delivered_ports for port in required_ports)


def node_input(
    graph: CompiledGraph,
    node_id: str,
    edge_states: dict[int, EdgeState],
) -> dict[str, Any]:
    """聚合节点的入边输入：fan_in 聚成 `{"in": [...]}`，普通节点按端口组装。"""
    node = graph.nodes[node_id]
    incoming = graph.edge_index.incoming_edges(node_id)
    if node.fan_in:
        return {"in": [edge_states[index].data for index in incoming if edge_states[index].delivered]}
    values: dict[str, Any] = {}
    for index in incoming:
        if not edge_states[index].delivered:
            continue
        values[graph.edges[index].to_port] = edge_states[index].data
    return values


def _now() -> str:
    return datetime.now(UTC).isoformat()

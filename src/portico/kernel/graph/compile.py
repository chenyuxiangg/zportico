"""编译产物：`CompiledGraph` / `CompiledNode` / `CompiledEdge` 与边索引。

语义基准：`docs/design/zportico-with-graph.html` §6.4；逐函数移植自
`zgraph-kernel/src/graph.rs`，并扩展「完整图 enter/end、自动复盘节点注入」。

编译在 run 启动前一次性完成：`CompiledGraph` 构造后不可变（只读共享），
运行期不再增删节点/边。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .dsl import (
    Dispatch,
    FailurePolicy,
    GateDefinition,
    GraphDefinition,
    GraphEdge,
    GraphNode,
    InputPort,
    McpNodeConfig,
    NodeType,
    OnGateFalse,
    OutputPort,
    PortType,
    SideEffect,
    Trigger,
)

REVIEW_NODE_ID = "__review__"

#: 编译后的节点。
@dataclass
class CompiledNode:
    """节点的不可变编译产物。"""

    id: str
    type: NodeType
    name: str
    step: str
    graph: str | None
    skill: str | None
    mcp: McpNodeConfig | None
    model: str | None
    reasoning_effort: str | None
    inputs: list[InputPort]
    outputs: list[OutputPort]
    trigger: Trigger
    dispatch: Dispatch
    max_attempts: int
    side_effect: SideEffect
    synthetic: bool = False
    fan_in: bool = False
    timeout_ms: int = 900_000
    #: 仅 subgraph 节点：父端口 → 子图 enter 端口 / 子图 end 端口 → 父端口。
    input_mapping: dict[str, str] = field(default_factory=dict)
    output_mapping: dict[str, str] = field(default_factory=dict)


#: 编译后的边（数组下标即边索引）。
@dataclass
class CompiledEdge:
    """边的不可变编译产物。"""

    index: int
    id: str
    from_node: str
    to_node: str
    to_port: str
    gate: GateDefinition | None
    on_gate_false: OnGateFalse


class EdgeIndex:
    """边索引（三张表，照抄 zgraph `EdgeIndex`；`Vec` 按边索引升序）。"""

    def __init__(self, edges: list[CompiledEdge]) -> None:
        self.outgoing: dict[str, list[int]] = {}
        self.incoming: dict[tuple[str, str], int] = {}
        self.incoming_by_node: dict[str, list[int]] = {}
        for edge in edges:
            self.outgoing.setdefault(edge.from_node, []).append(edge.index)
            self.incoming_by_node.setdefault(edge.to_node, []).append(edge.index)
            # setdefault：fan_in 节点允许多条入边指向同一端口，保留首条。
            self.incoming.setdefault((edge.to_node, edge.to_port), edge.index)

    def outgoing_edges(self, node_id: str) -> list[int]:
        """节点的出边（升序）。"""
        return self.outgoing.get(node_id, [])

    def incoming_edges(self, node_id: str) -> list[int]:
        """节点的全部入边（升序）。"""
        return self.incoming_by_node.get(node_id, [])

    def incoming_edge(self, node_id: str, port: str) -> int | None:
        """指定目标端口上的入边（至多一条）。"""
        return self.incoming.get((node_id, port))


@dataclass
class CompiledGraph:
    """编译后的图（不可变）。"""

    graph_hash: str
    graph_id: str
    name: str
    dsl_json: str
    nodes: dict[str, CompiledNode]
    node_order: list[str]
    edges: list[CompiledEdge]
    entry_points: list[str]
    edge_index: EdgeIndex
    failure_policy: FailurePolicy = FailurePolicy.fail
    review_node: str | None = None
    max_tokens: int | None = None
    max_cost: float | None = None

    def node_count(self) -> int:
        """节点数。"""
        return len(self.nodes)

    def edge_count(self) -> int:
        """边数。"""
        return len(self.edges)


def compile_graph(
    definition: GraphDefinition,
    graph_hash: str,
    dsl_json: str,
) -> CompiledGraph:
    """把通过校验的 `GraphDefinition` 编译为不可变产物。"""
    nodes, node_order = _compile_nodes(definition.nodes)
    edges = _compile_edges(definition.edges)
    review_node = _inject_review(definition, nodes, node_order, edges)
    edge_index = EdgeIndex(edges)
    return CompiledGraph(
        graph_hash=graph_hash,
        graph_id=definition.id,
        name=definition.name,
        dsl_json=dsl_json,
        nodes=nodes,
        node_order=node_order,
        edges=edges,
        entry_points=[node.id for node in definition.nodes if node.type is NodeType.enter],
        edge_index=edge_index,
        failure_policy=definition.failure_policy,
        review_node=review_node,
        max_tokens=definition.max_tokens,
        max_cost=definition.max_cost,
    )


def _compile_nodes(nodes: list[GraphNode]) -> tuple[dict[str, CompiledNode], list[str]]:
    table: dict[str, CompiledNode] = {}
    order: list[str] = []
    for node in nodes:
        table[node.id] = _compile_node(node)
        order.append(node.id)
    return table, order


def _compile_node(node: GraphNode) -> CompiledNode:
    if node.type is NodeType.enter:
        inputs: list[InputPort] = []
        outputs = node.outputs or [OutputPort(name="out")]
    elif node.type is NodeType.end:
        inputs = node.inputs or [InputPort(name="in")]
        outputs = []
    else:
        inputs = node.inputs
        outputs = node.outputs
    return CompiledNode(
        id=node.id,
        type=node.type,
        name=node.name or node.id,
        step=node.step,
        graph=node.graph,
        skill=node.skill,
        mcp=node.mcp,
        model=node.model,
        reasoning_effort=node.reasoning_effort,
        inputs=inputs,
        outputs=outputs,
        trigger=node.trigger,
        dispatch=node.dispatch,
        max_attempts=node.max_attempts,
        side_effect=node.side_effect,
        timeout_ms=node.timeout_ms,
        input_mapping=dict(node.input_mapping),
        output_mapping=dict(node.output_mapping),
    )


def _compile_edges(edges: list[GraphEdge]) -> list[CompiledEdge]:
    compiled: list[CompiledEdge] = []
    for index, edge in enumerate(edges):
        compiled.append(
            CompiledEdge(
                index=index,
                id=edge.id or str(index),
                from_node=edge.from_node,
                to_node=edge.to_node,
                to_port=edge.to_port,
                gate=edge.gate,
                on_gate_false=edge.on_gate_false,
            )
        )
    return compiled


def _unique_review_id(nodes: dict[str, CompiledNode]) -> str:
    candidate = REVIEW_NODE_ID
    suffix = 1
    while candidate in nodes:
        candidate = f"{REVIEW_NODE_ID}_{suffix}"
        suffix += 1
    return candidate


def _inject_review(
    definition: GraphDefinition,
    nodes: dict[str, CompiledNode],
    node_order: list[str],
    edges: list[CompiledEdge],
) -> str | None:
    """在 `end` 前注入 `__review__` 复盘节点（§5.7）。

    只对「恰有一个 end」的完整图生效；返回注入的复盘节点 id（未注入为 None）。
    """
    if not definition.review.enabled:
        return None
    end_ids = [node.id for node in definition.nodes if node.type is NodeType.end]
    if len(end_ids) != 1:
        return None
    end_id = end_ids[0]
    review_id = _unique_review_id(nodes)
    nodes[review_id] = CompiledNode(
        id=review_id,
        type=NodeType.step,
        name="复盘",
        step=definition.review.step,
        graph=None,
        skill=None,
        mcp=None,
        model=None,
        reasoning_effort=None,
        inputs=[InputPort(name="in", port_type=PortType.any, required=True)],
        outputs=[OutputPort(name="out", port_type=PortType.any)],
        trigger=Trigger.all,
        dispatch=definition.review.dispatch,
        max_attempts=1,
        side_effect=SideEffect.none,
        synthetic=True,
        fan_in=True,
    )
    node_order.insert(node_order.index(end_id), review_id)
    end_node = nodes[end_id]
    end_port = end_node.inputs[0].name if end_node.inputs else "in"
    for edge in edges:
        if edge.to_node == end_id:
            edge.to_node = review_id
            edge.to_port = "in"
    edges.append(
        CompiledEdge(
            index=len(edges),
            id=f"{review_id}->{end_id}",
            from_node=review_id,
            to_node=end_id,
            to_port=end_port,
            gate=None,
            on_gate_false=OnGateFalse.settle,
        )
    )
    return review_id

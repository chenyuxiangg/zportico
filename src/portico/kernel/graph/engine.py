"""图运行态：`GraphRun` 控制原语（移植自 zgraph 状态机语义）与内存 `GraphEngine`。

语义基准：`docs/design/zportico-with-graph.html` §6.3 / §9.4。

- `GraphRun` 是图状态机的唯一真相源：每次控制原语都先做合法性守卫
  （就绪判定 + 迁移矩阵），非法操作抛 `GraphRunError`。
- `GraphEngine`（M0 内存版）：图资产目录 + 会话绑定；SQLite 持久化在 M1。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..types import Usage
from .compile import CompiledGraph
from .dsl import FailurePolicy, OnGateFalse
from .flow import EdgeState, node_input, node_ready, publish
from .state import NodeStatus, RunStatus, can_transition, is_terminal

_FAILED_SOURCES = frozenset(
    {
        NodeStatus.Crashed,
        NodeStatus.TimedOut,
        NodeStatus.Cancelled,
        NodeStatus.Skipped,
    }
)


class GraphRunError(Exception):
    """非法状态迁移或未就绪操作。"""


@dataclass
class NodeState:
    """一个节点的运行时状态。"""

    status: NodeStatus = NodeStatus.Pending
    attempt: int = 0
    input: dict[str, Any] = field(default_factory=dict)
    output: Any = None
    error: str | None = None
    #: `graph_ask_user` 挂起时的提问，供界面展示并回填答案。
    question: str | None = None


class GraphRun:
    """一次会话内图执行的运行态。"""

    def __init__(self, graph: CompiledGraph) -> None:
        self.graph = graph
        self.status = RunStatus.Running
        self.node_states: dict[str, NodeState] = {
            node_id: NodeState() for node_id in graph.node_order
        }
        self.edge_states: dict[int, EdgeState] = {
            index: EdgeState(index) for index in range(len(graph.edges))
        }
        self.usage: Usage = Usage()
        self._refresh_ready()

    # ---- 只读视图 ----

    def is_complete(self) -> bool:
        """所有节点都进入终态。"""
        return all(is_terminal(state.status) for state in self.node_states.values())

    def snapshot(self) -> dict[str, Any]:
        """运行态快照（给主 Agent 上下文 / 前端 / trace）。"""
        return {
            "graph_id": self.graph.graph_id,
            "graph_hash": self.graph.graph_hash,
            "run_status": self.status.value,
            "usage": self.usage.model_dump(mode="json"),
            "nodes": {
                node_id: {
                    "status": state.status.value,
                    "attempt": state.attempt,
                    "output": state.output,
                    "error": state.error,
                    "question": state.question,
                }
                for node_id, state in self.node_states.items()
            },
            "edges": {
                self.graph.edges[index].id: {
                    "delivered": state.delivered,
                    "verdict": state.verdict,
                    "data": state.data,
                }
                for index, state in self.edge_states.items()
            },
        }

    # ---- 控制原语 ----

    def activate(self, node_id: str) -> NodeState:
        """Ready → Running（要求输入就绪）。"""
        state = self._require(node_id, NodeStatus.Ready)
        if not node_ready(self.graph, node_id, self.edge_states):
            raise GraphRunError(f"节点 {node_id} 输入未就绪，不能激活")
        state.status = NodeStatus.Running
        state.attempt += 1
        state.input = node_input(self.graph, node_id, self.edge_states)
        return state

    def complete(self, node_id: str, output: Any) -> list[Any]:
        """Running → Completed，并把产出发布到出边。"""
        state = self._require(node_id, NodeStatus.Running)
        state.status = NodeStatus.Completed
        state.output = output
        deliveries = publish(self.graph, node_id, output, self.edge_states)
        self._cascade_skip()
        self._refresh_ready()
        self._check_settle()
        return deliveries

    def fail(self, node_id: str, error: str) -> NodeState:
        """Running 失败：fail 策略冷峻失败；recover 策略重试/降级。"""
        state = self._require(node_id, NodeStatus.Running)
        state.error = error
        node = self.graph.nodes[node_id]
        retry = (
            self.graph.failure_policy is FailurePolicy.recover
            and state.attempt < node.max_attempts
            and can_transition(state.status, NodeStatus.Ready, recover=True)
        )
        if retry:
            state.status = NodeStatus.Ready
            self._check_settle()
            return state
        state.status = NodeStatus.Crashed
        if self.graph.failure_policy is FailurePolicy.fail:
            self.status = RunStatus.Failed
            return state
        self._cascade_skip()
        self._refresh_ready()
        self._check_settle()
        return state

    def skip(self, node_id: str, reason: str) -> NodeState:
        """显式跳过 Pending/Ready 节点（编排层降级动作）。"""
        state = self._require(node_id, NodeStatus.Pending, NodeStatus.Ready)
        state.status = NodeStatus.Skipped
        state.error = reason
        self._cascade_skip()
        self._refresh_ready()
        self._check_settle()
        return state

    def cancel(self, node_id: str) -> NodeState:
        """取消 Pending/Ready/Running/WaitingHuman 节点。"""
        state = self.node_states[node_id]
        if not can_transition(state.status, NodeStatus.Cancelled):
            raise GraphRunError(f"节点 {node_id} 状态 {state.status.value} 不能取消")
        state.status = NodeStatus.Cancelled
        self._cascade_skip()
        self._refresh_ready()
        self._check_settle()
        return state

    def timeout(self, node_id: str) -> NodeState:
        """Running 节点超时。"""
        state = self._require(node_id, NodeStatus.Running)
        state.status = NodeStatus.TimedOut
        if self.graph.failure_policy is FailurePolicy.fail:
            self.status = RunStatus.Failed
            return state
        self._cascade_skip()
        self._refresh_ready()
        self._check_settle()
        return state

    def wait_human(self, node_id: str) -> NodeState:
        """Pending/Ready → WaitingHuman（等人工决策）。"""
        state = self._require(node_id, NodeStatus.Pending, NodeStatus.Ready)
        state.status = NodeStatus.WaitingHuman
        return state

    def decide_human(
        self, node_id: str, *, approved: bool, answer: str | None = None
    ) -> NodeState:
        """人工决策：批准 → Completed（发布输入或用户答案作为产出）；驳回 → Cancelled。"""
        state = self._require(node_id, NodeStatus.WaitingHuman)
        if approved:
            state.status = NodeStatus.Completed
            state.output = {"answer": answer} if answer is not None else state.input
            publish(self.graph, node_id, state.output, self.edge_states)
        else:
            state.status = NodeStatus.Cancelled
        self._cascade_skip()
        self._refresh_ready()
        self._check_settle()
        return state

    def rework(self, node_id: str) -> NodeState:
        """返工：把节点重置为 Ready（重新执行），并把下游重置为 Pending、清空其入边。"""
        if node_id not in self.node_states:
            raise GraphRunError(f"节点 {node_id} 不存在")
        state = self.node_states[node_id]
        if state.status is not NodeStatus.Completed and state.status not in _FAILED_SOURCES:
            raise GraphRunError(f"节点 {node_id} 状态 {state.status.value} 不能返工")
        state.status = NodeStatus.Ready
        state.output = None
        state.error = None
        state.attempt += 1
        for downstream in self._downstream(node_id):
            target = self.node_states[downstream]
            target.status = NodeStatus.Pending
            target.input = {}
            target.output = None
            target.error = None
            for index in self.graph.edge_index.incoming_edges(downstream):
                edge_state = self.edge_states[index]
                edge_state.delivered = False
                edge_state.settled = False
                edge_state.data = None
                edge_state.verdict = None
        self._refresh_ready()
        self._check_settle()
        return state

    def add_usage(self, usage: Usage) -> None:
        """累加子 Agent 用量（主 Agent 用量由管线另行记账）。"""
        self.usage = Usage(
            input_tokens=self.usage.input_tokens + usage.input_tokens,
            output_tokens=self.usage.output_tokens + usage.output_tokens,
            reasoning_tokens=self.usage.reasoning_tokens + usage.reasoning_tokens,
            cost_usd=(self.usage.cost_usd or 0.0) + (usage.cost_usd or 0.0),
        )

    def budget_exceeded(self) -> bool:
        """是否超过图级 max_tokens / max_cost（P1 预算）。"""
        if self.graph.max_tokens is not None:
            total = self.usage.input_tokens + self.usage.output_tokens
            if total > self.graph.max_tokens:
                return True
        if self.graph.max_cost is not None:
            cost = self.usage.cost_usd or 0.0
            if cost > self.graph.max_cost:
                return True
        return False

    def abort_budget(self, node_id: str, message: str) -> None:
        """预算超限：当前节点按 Crashed 收口、整图 Failed（不可续）。"""
        state = self.node_states.get(node_id)
        if state is not None and state.status is NodeStatus.Running:
            state.status = NodeStatus.Crashed
            state.error = f"BUDGET_EXCEEDED: {message}"
        self.status = RunStatus.Failed

    def _downstream(self, node_id: str) -> list[str]:
        seen: set[str] = set()
        queue = [node_id]
        order: list[str] = []
        while queue:
            current = queue.pop()
            for index in self.graph.edge_index.outgoing_edges(current):
                target = self.graph.edges[index].to_node
                if target in seen:
                    continue
                seen.add(target)
                order.append(target)
                queue.append(target)
        return order

    def write_edge(self, edge_id: str, data: Any) -> None:
        """显式向一条边写数据（人工节点 / 外部注入）。"""
        edge = next((edge for edge in self.graph.edges if edge.id == edge_id), None)
        if edge is None:
            raise GraphRunError(f"边 {edge_id} 不存在")
        state = self.edge_states[edge.index]
        state.data = data
        state.delivered = True
        self._refresh_ready()
        self._check_settle()

    # ---- 内部 ----

    def _require(self, node_id: str, *allowed: NodeStatus) -> NodeState:
        if node_id not in self.node_states:
            raise GraphRunError(f"节点 {node_id} 不存在")
        state = self.node_states[node_id]
        if state.status not in allowed:
            expected = [status.value for status in allowed]
            raise GraphRunError(
                f"节点 {node_id} 状态 {state.status.value} 不允许该操作（期望 {expected}）"
            )
        return state

    def _refresh_ready(self) -> None:
        """把满足条件的 Pending 节点推进为 Ready（含 fan_in 部分输入兜底）。"""
        changed = True
        while changed:
            changed = False
            for node_id, state in self.node_states.items():
                if state.status is not NodeStatus.Pending:
                    continue
                if self._should_be_ready(node_id):
                    state.status = NodeStatus.Ready
                    changed = True

    def _should_be_ready(self, node_id: str) -> bool:
        node = self.graph.nodes[node_id]
        incoming = self.graph.edge_index.incoming_edges(node_id)
        if node.fan_in:
            delivered = all(self.edge_states[index].delivered for index in incoming)
            all_sources_terminal = all(
                is_terminal(self.node_states[self.graph.edges[index].from_node].status)
                for index in incoming
            )
            return delivered or all_sources_terminal
        return node_ready(self.graph, node_id, self.edge_states)

    def _cascade_skip(self) -> None:
        """上游失败/跳过 → 依赖它的 Pending 节点级联 Skipped。"""
        changed = True
        while changed:
            changed = False
            for node_id, state in self.node_states.items():
                if state.status is not NodeStatus.Pending:
                    continue
                node = self.graph.nodes[node_id]
                if node.fan_in:
                    continue
                for port in (port.name for port in node.inputs if port.required):
                    index = self.graph.edge_index.incoming_edge(node_id, port)
                    if index is None:
                        continue
                    edge = self.graph.edges[index]
                    edge_state = self.edge_states[index]
                    if edge_state.settled and not edge_state.delivered:
                        if edge.on_gate_false is OnGateFalse.settle:
                            state.status = NodeStatus.Skipped
                            state.error = f"入边 {edge.id} 门控未通过，降级跳过"
                            changed = True
                            break
                        continue  # defer：不结算，等返工
                    source = edge.from_node
                    if self.node_states[source].status in _FAILED_SOURCES:
                        state.status = NodeStatus.Skipped
                        state.error = f"上游节点 {source} 失败/跳过，本节点降级跳过"
                        changed = True
                        break

    def _check_settle(self) -> None:
        if self.status is not RunStatus.Running or not self.is_complete():
            return
        crashed = any(
            state.status in (NodeStatus.Crashed, NodeStatus.TimedOut)
            for state in self.node_states.values()
        )
        self.status = RunStatus.Failed if crashed else RunStatus.Completed


class GraphEngine:
    """图资产目录 + 会话绑定（M0 内存版；SQLite 持久化在 M1）。"""

    def __init__(self) -> None:
        self._models: dict[str, CompiledGraph] = {}
        self._runs: dict[str, GraphRun] = {}

    def register(self, graph: CompiledGraph) -> None:
        """登记一张已编译的图（同 id 覆盖）。"""
        self._models[graph.graph_id] = graph

    def get(self, graph_id: str) -> CompiledGraph | None:
        """按 id 取图。"""
        return self._models.get(graph_id)

    def bind(self, session_id: str, graph_id: str) -> GraphRun:
        """把会话绑定到图，创建运行态。"""
        graph = self._models.get(graph_id)
        if graph is None:
            raise GraphRunError(f"图资产 {graph_id} 不存在")
        run = GraphRun(graph)
        self._runs[session_id] = run
        return run

    def run_for(self, session_id: str) -> GraphRun | None:
        """取会话的运行态；未绑定返回 None（退化）。"""
        return self._runs.get(session_id)

    def unbind(self, session_id: str) -> None:
        """解绑会话。"""
        self._runs.pop(session_id, None)

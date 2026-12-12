"""agent.graph：主 Agent 监督者（图控制器）。

M2 形态：主 Agent 在现有 `_run_rounds` 工具循环里调用图控制工具推进图；
「严格按图推进」由内核 `GraphRun` 的守卫保证（只能激活就绪节点、只能合法迁移）。
子 Agent 派发（`graph_dispatch`）在 M3 加入。
"""

from __future__ import annotations

from typing import Any

from portico_agent_graph_service import GraphService

from portico.kernel.graph import GraphRun, GraphRunError, NodeStatus
from portico.kernel.tooling import ToolResult, ToolSpec
from portico.kernel.types import CanonicalRequest, ToolDef

PLUGIN_ID = "agent.graph"

_ANY = {"type": ["object", "string", "number", "boolean", "array", "null"]}


def _def(
    name: str,
    description: str,
    parameters: dict[str, Any],
    *,
    requires_approval: bool = False,
    timeout_s: float = 30.0,
) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=description,
        parameters=parameters,
        requires_approval=requires_approval,
        timeout_s=timeout_s,
        provider=PLUGIN_ID,
    )


_TOOLS: list[ToolSpec] = [
    _def(
        "graph_snapshot",
        "读取当前图结构、节点状态与边数据快照（也可直接用系统注入的 graph 块）。",
        {"type": "object", "properties": {}, "additionalProperties": False},
    ),
    _def(
        "graph_read_node_input",
        "读取某节点聚合后的入边输入（按 to_port 组装）。",
        {
            "type": "object",
            "properties": {"node_id": {"type": "string", "description": "节点 id"}},
            "required": ["node_id"],
            "additionalProperties": False,
        },
    ),
    _def(
        "graph_activate",
        "激活一个已就绪节点（Ready→Running）。未就绪会被内核拒绝。",
        {
            "type": "object",
            "properties": {"node_id": {"type": "string", "description": "节点 id"}},
            "required": ["node_id"],
            "additionalProperties": False,
        },
    ),
    _def(
        "graph_complete",
        "完成一个 Running 节点并发布产出到出边（触发门控与投递）。output 为任意 JSON。",
        {
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "output": {"description": "节点产出（任意 JSON）"},
            },
            "required": ["node_id", "output"],
            "additionalProperties": False,
        },
    ),
    _def(
        "graph_fail",
        "将 Running 节点标记失败。按图 failure_policy：fail 整图冷峻失败；recover 重试/降级。",
        {
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "error": {"type": "string"},
            },
            "required": ["node_id", "error"],
            "additionalProperties": False,
        },
    ),
    _def(
        "graph_skip",
        "跳过一个 Pending/Ready 节点（recover 降级），并级联跳过依赖它的下游。",
        {
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["node_id"],
            "additionalProperties": False,
        },
    ),
    _def(
        "graph_write_edge",
        "显式向一条边写数据（人工节点或外部注入）。",
        {
            "type": "object",
            "properties": {
                "edge_id": {"type": "string"},
                "data": {"description": "写入边槽的 JSON"},
            },
            "required": ["edge_id", "data"],
            "additionalProperties": False,
        },
        requires_approval=True,
    ),
    _def(
        "graph_human",
        "挂起节点等待人工决策（Pending→WaitingHuman）。",
        {
            "type": "object",
            "properties": {"node_id": {"type": "string"}},
            "required": ["node_id"],
            "additionalProperties": False,
        },
        requires_approval=True,
    ),
]


def render_graph_block(run: GraphRun) -> str:
    """给主 Agent 的系统块：图结构 + 节点态 + 边态 + 推进规则。"""
    lines = [
        "## 图模型执行状态",
        f"图：{run.graph.name}（{run.graph.graph_id}）",
        f"运行状态：{run.status.value}",
        "",
        "节点：",
    ]
    for node_id in run.graph.node_order:
        state = run.node_states[node_id]
        extra = ""
        if state.attempt:
            extra += f" attempt={state.attempt}"
        if state.error:
            extra += f" error={state.error[:80]}"
        lines.append(f"- {node_id} [{state.status.value}]{extra}")
    lines.append("")
    lines.append("边：")
    for index, edge in enumerate(run.graph.edges):
        state = run.edge_states[index]
        marker = "已投递" if state.delivered else "未投递"
        lines.append(f"- {edge.id}: {edge.from_node}→{edge.to_node}（{marker}）")
    lines += [
        "",
        "规则：严格按图推进；只能对 Ready 节点 graph_activate；"
        "完成后用 graph_complete（output 为 JSON）；失败 graph_fail；跳过 graph_skip；"
        "写边 graph_write_edge；等人工 graph_human。不要绕图或跳序。",
    ]
    return "\n".join(lines)


def _require_str(arguments: dict[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value:
        raise GraphRunError(f"缺少参数 {key}")
    return value


def _handle_snapshot(run: GraphRun, arguments: dict[str, Any]) -> Any:
    del arguments
    return run.snapshot()


def _handle_read_node_input(run: GraphRun, arguments: dict[str, Any]) -> Any:
    node_id = _require_str(arguments, "node_id")
    state = run.node_states.get(node_id)
    if state is None:
        raise GraphRunError(f"节点 {node_id} 不存在")
    return {"node_id": node_id, "status": state.status.value, "input": state.input}


def _handle_activate(run: GraphRun, arguments: dict[str, Any]) -> Any:
    node_id = _require_str(arguments, "node_id")
    state = run.activate(node_id)
    return {"node_id": node_id, "status": state.status.value, "input": state.input}


def _handle_complete(run: GraphRun, arguments: dict[str, Any]) -> Any:
    node_id = _require_str(arguments, "node_id")
    deliveries = run.complete(node_id, arguments.get("output"))
    ready = [
        node_id_
        for node_id_, state in run.node_states.items()
        if state.status is NodeStatus.Ready
    ]
    return {
        "node_id": node_id,
        "status": run.node_states[node_id].status.value,
        "deliveries": [
            {"edge_id": delivery.edge_id, "to_node": delivery.to_node, "to_port": delivery.to_port}
            for delivery in deliveries
        ],
        "ready_next": ready,
    }


def _handle_fail(run: GraphRun, arguments: dict[str, Any]) -> Any:
    node_id = _require_str(arguments, "node_id")
    state = run.fail(node_id, str(arguments.get("error") or ""))
    return {"node_id": node_id, "status": state.status.value, "run_status": run.status.value}


def _handle_skip(run: GraphRun, arguments: dict[str, Any]) -> Any:
    node_id = _require_str(arguments, "node_id")
    state = run.skip(node_id, str(arguments.get("reason") or ""))
    return {"node_id": node_id, "status": state.status.value, "run_status": run.status.value}


def _handle_write_edge(run: GraphRun, arguments: dict[str, Any]) -> Any:
    edge_id = _require_str(arguments, "edge_id")
    run.write_edge(edge_id, arguments.get("data"))
    return {"edge_id": edge_id, "delivered": True}


def _handle_human(run: GraphRun, arguments: dict[str, Any]) -> Any:
    node_id = _require_str(arguments, "node_id")
    state = run.wait_human(node_id)
    return {"node_id": node_id, "status": state.status.value}


_HANDLERS = {
    "graph_snapshot": _handle_snapshot,
    "graph_read_node_input": _handle_read_node_input,
    "graph_activate": _handle_activate,
    "graph_complete": _handle_complete,
    "graph_fail": _handle_fail,
    "graph_skip": _handle_skip,
    "graph_write_edge": _handle_write_edge,
    "graph_human": _handle_human,
}


class GraphController:
    """`graph_controller` + `tool_provider` 能力实现。"""

    plugin_id = PLUGIN_ID

    def __init__(self, service: GraphService) -> None:
        self._service = service
        self._active: dict[str, GraphRun] = {}

    # ---- 管线接入 ----

    def bind(self, req: CanonicalRequest) -> GraphRun | None:
        """按会话取运行态（内存缓存优先，未绑定返回 None 即退化）。"""
        session_id = req.conversation_id or ""
        if not session_id:
            return None
        run = self._active.get(session_id)
        if run is None:
            run = self._service.run_for(session_id)
            if run is None:
                return None
            self._active[session_id] = run
        return run

    def prepare(self, bound: CanonicalRequest, run: GraphRun) -> CanonicalRequest:
        """注入 graph 系统块 + 图控制工具（缺省工具集为空时也可靠它工作）。"""
        bound = bound.with_system_block(
            "graph", render_graph_block(run), order=45, source=PLUGIN_ID
        )
        existing = {tool.name for tool in bound.tools}
        extra = [_tool_to_def(spec) for spec in self.tools() if spec.name not in existing]
        if extra:
            bound = bound.model_copy(update={"tools": [*bound.tools, *extra]})
        return bound

    def release(self, session_id: str) -> None:
        """会话卸载时释放内存运行态。"""
        self._active.pop(session_id, None)

    # ---- tool_provider ----

    def tools(self) -> list[ToolSpec]:
        return list(_TOOLS)

    async def execute(
        self, name: str, arguments: dict[str, Any], *, context: Any = None
    ) -> Any:
        session_id = str((context or {}).get("session_id") or "")
        run = self._active.get(session_id)
        if run is None:
            run = self._service.run_for(session_id)
            if run is None:
                raise GraphRunError(f"会话 {session_id} 未绑定图")
            self._active[session_id] = run
        handler = _HANDLERS.get(name)
        if handler is None:
            raise KeyError(f"未知图控制工具：{name}")
        result = handler(run, dict(arguments or {}))
        self._service.save_run(session_id, run)
        return ToolResult(
            value=result,
            meta={"tool": name, "run_status": run.status.value},
        )


def _tool_to_def(spec: ToolSpec) -> ToolDef:
    return ToolDef(
        name=spec.name,
        description=spec.description,
        parameters=spec.parameters,
        requires_approval=spec.requires_approval,
        vendor={"provider": spec.provider},
    )

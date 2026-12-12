"""agent.graph：主 Agent 监督者（图控制器）。

M2：主 Agent 在现有 `_run_rounds` 工具循环里调用图控制工具推进图。
M3：新增 `graph_dispatch` / `graph_advance` —— 把 `step` 节点派发给独立上下文的
子 Agent（子会话复用整条 pipeline），并装载节点 skill / model / reasoning_effort；
`__review__` 复盘节点的输入取「全链路过程」。
"""

from __future__ import annotations

import json
from typing import Any

from portico_agent_graph_service import GraphService

from portico.kernel.graph import GraphRun, GraphRunError, NodeStatus, NodeType
from portico.kernel.tooling import SKILLS_CAPABILITY, ToolResult, ToolSpec
from portico.kernel.types import (
    CanonicalRequest,
    ContentPart,
    Item,
    RequestContext,
    SamplingParams,
    StreamEvent,
    SystemBlock,
    ToolDef,
)

PLUGIN_ID = "agent.graph"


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


_NODE_PARAMS = {
    "type": "object",
    "properties": {"node_id": {"type": "string", "description": "节点 id"}},
    "required": ["node_id"],
    "additionalProperties": False,
}

_TOOLS: list[ToolSpec] = [
    _def(
        "graph_snapshot",
        "读取当前图结构、节点状态与边数据快照（也可直接用系统注入的 graph 块）。",
        {"type": "object", "properties": {}, "additionalProperties": False},
    ),
    _def(
        "graph_read_node_input",
        "读取某节点聚合后的入边输入（按 to_port 组装）。",
        _NODE_PARAMS,
    ),
    _def(
        "graph_activate",
        "激活一个已就绪节点（Ready→Running）。未就绪会被内核拒绝。",
        _NODE_PARAMS,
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
        "graph_dispatch",
        "把节点派发给独立上下文的子 Agent 执行（缺省执行方式），产出回写节点并发布到出边。",
        {
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "instruction": {"type": "string", "description": "可选的追加指令"},
            },
            "required": ["node_id"],
            "additionalProperties": False,
        },
    ),
    _def(
        "graph_advance",
        "自动派发所有当前就绪的 step/subgraph 节点（严格推进的便捷原语）。",
        {"type": "object", "properties": {}, "additionalProperties": False},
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
        _NODE_PARAMS,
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
        "规则：严格按图推进；只能对 Ready 节点 graph_activate / graph_dispatch；"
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
            {"edge_id": d.edge_id, "to_node": d.to_node, "to_port": d.to_port}
            for d in deliveries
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

    def __init__(self, service: GraphService, *, runtime: Any = None) -> None:
        self._service = service
        self._runtime = runtime
        self._active: dict[str, GraphRun] = {}
        self._session_model: dict[str, str] = {}
        self._session_workspace: dict[str, str] = {}

    # ---- 管线接入 ----

    def bind(self, req: CanonicalRequest) -> GraphRun | None:
        """按会话取运行态（内存缓存优先，未绑定返回 None 即退化）。"""
        session_id = req.conversation_id or ""
        if not session_id:
            return None
        self._session_model[session_id] = req.model
        workspace = req.metadata.get("workspace")
        if workspace:
            self._session_workspace[session_id] = str(workspace)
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
        self._session_model.pop(session_id, None)
        self._session_workspace.pop(session_id, None)

    # ---- tool_provider ----

    def tools(self) -> list[ToolSpec]:
        return list(_TOOLS)

    async def execute(
        self, name: str, arguments: dict[str, Any], *, context: Any = None
    ) -> Any:
        session_id = str((context or {}).get("session_id") or "")
        if name == "graph_dispatch":
            return await self._dispatch_tool(session_id, dict(arguments or {}))
        if name == "graph_advance":
            return await self._advance_tool(session_id)
        run = self._run(session_id)
        handler = _HANDLERS.get(name)
        if handler is None:
            raise KeyError(f"未知图控制工具：{name}")
        result = handler(run, dict(arguments or {}))
        self._service.save_run(session_id, run)
        return ToolResult(value=result, meta={"tool": name, "run_status": run.status.value})

    # ---- 子 Agent 派发 ----

    async def _dispatch_tool(self, session_id: str, arguments: dict[str, Any]) -> ToolResult:
        node_id = _require_str(arguments, "node_id")
        instruction = arguments.get("instruction")
        result = await self._dispatch(session_id, node_id, instruction)
        return ToolResult(value=result, meta={"tool": "graph_dispatch", "node_id": node_id})

    async def _advance_tool(self, session_id: str) -> ToolResult:
        run = self._run(session_id)
        dispatched: list[dict[str, Any]] = []
        for node_id in list(run.graph.node_order):
            state = run.node_states[node_id]
            node = run.graph.nodes[node_id]
            if state.status is not NodeStatus.Ready:
                continue
            if node.type in (NodeType.enter, NodeType.end):
                continue
            dispatched.append(await self._dispatch(session_id, node_id, None))
        return ToolResult(
            value={"dispatched": dispatched, "run_status": run.status.value},
            meta={"tool": "graph_advance", "count": len(dispatched)},
        )

    async def _dispatch(
        self, session_id: str, node_id: str, instruction: str | None
    ) -> dict[str, Any]:
        if self._runtime is None:
            raise GraphRunError("图控制器未绑定运行时，无法派发子 Agent")
        run = self._run(session_id)
        node = run.graph.nodes[node_id]
        state = run.activate(node_id)
        user_text = (
            _review_prompt(run, instruction)
            if node.synthetic
            else _node_prompt(node, state.input, instruction)
        )
        child = self._build_child_request(session_id, node, state, user_text)
        rc = RequestContext(
            request_id=child.id,
            trace_id=child.trace_id,
            conversation_id=child.conversation_id,
            client="graph",
            endpoint="graph.dispatch",
        )
        events = [event async for event in self._runtime.stream_chat(child, rc)]
        output = _collect_output(events)
        deliveries = run.complete(node_id, output)
        self._service.save_run(session_id, run)
        return {
            "node_id": node_id,
            "status": run.node_states[node_id].status.value,
            "output": output,
            "deliveries": [
                {"edge_id": d.edge_id, "to_node": d.to_node, "to_port": d.to_port}
                for d in deliveries
            ],
            "ready_next": [
                node_id_
                for node_id_, s in run.node_states.items()
                if s.status is NodeStatus.Ready
            ],
        }

    def _build_child_request(
        self, session_id: str, node: Any, state: Any, user_text: str
    ) -> CanonicalRequest:
        instance = state.attempt
        conversation_id = f"{session_id}/node/{node.id}/{instance}"
        blocks = [SystemBlock(name="node_step", text=node.step, order=40, source=PLUGIN_ID)]
        skill_body = self._load_skill(session_id, node.skill)
        if skill_body:
            blocks.append(
                SystemBlock(name="node_skill", text=skill_body, order=41, source=PLUGIN_ID)
            )
        params = SamplingParams(reasoning_effort=node.reasoning_effort)
        metadata: dict[str, Any] = {}
        workspace = self._session_workspace.get(session_id)
        if workspace:
            metadata["workspace"] = workspace
        return CanonicalRequest(
            id=f"{session_id}:{node.id}:{instance}",
            trace_id=f"{session_id}:{node.id}:{instance}",
            conversation_id=conversation_id,
            model=node.model or self._session_model.get(session_id, ""),
            items=[
                Item(
                    type="message",
                    role="user",
                    content=[ContentPart(type="text", text=user_text)],
                )
            ],
            system_blocks=blocks,
            params=params,
            metadata=metadata,
        )

    def _load_skill(self, session_id: str, skill_name: str | None) -> str:
        if not skill_name:
            return ""
        caps = getattr(self._runtime, "capabilities", None)
        skills = caps.get(SKILLS_CAPABILITY) if caps is not None else None
        if skills is None:
            return ""
        workspace = self._session_workspace.get(session_id)
        try:
            skill = skills.load(skill_name, workspace)
        except Exception:  # noqa: BLE001 - 技能缺失不应中断派发
            return ""
        return f"# 技能 {skill.name}\n\n{skill.body}"

    def _run(self, session_id: str) -> GraphRun:
        run = self._active.get(session_id)
        if run is None:
            run = self._service.run_for(session_id)
            if run is None:
                raise GraphRunError(f"会话 {session_id} 未绑定图")
            self._active[session_id] = run
        return run


def _node_prompt(node: Any, node_input: dict[str, Any], instruction: str | None) -> str:
    lines = [
        f"## 节点：{node.name}（{node.id}）",
        "步骤：",
        node.step or "（无显式步骤，按节点名称执行）",
        "",
        "输入（来自前序节点出边）：",
        json.dumps(node_input, ensure_ascii=False, indent=2),
    ]
    if instruction:
        lines += ["", "额外指令：", instruction]
    lines += ["", "只完成本步骤，输出 JSON（不要输出无关解释）。"]
    return "\n".join(lines)


def _review_prompt(run: GraphRun, instruction: str | None) -> str:
    lines = [
        "## 复盘节点",
        "请回顾以下全流程各节点的操作过程与产出，检查整体目标是否达成、"
        "是否存在遗漏/冲突/未完成项，输出复盘结论（JSON）。",
        "",
        "过程：",
    ]
    for node_id in run.graph.node_order:
        state = run.node_states[node_id]
        status = state.status.value
        detail = json.dumps(state.output, ensure_ascii=False)[:400] if state.output is not None else ""
        error = f" error={state.error}" if state.error else ""
        lines.append(f"- {node_id} [{status}]{error} {detail}")
    if instruction:
        lines += ["", "额外指令：", instruction]
    return "\n".join(lines)


def _collect_output(events: list[StreamEvent]) -> Any:
    texts = [event.text for event in events if event.type == "text.delta" and event.text]
    text = "".join(texts).strip()
    if not text:
        return {"text": ""}
    stripped = text
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            stripped = "\n".join(lines[1:-1])
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return {"text": text}


def _tool_to_def(spec: ToolSpec) -> ToolDef:
    return ToolDef(
        name=spec.name,
        description=spec.description,
        parameters=spec.parameters,
        requires_approval=spec.requires_approval,
        vendor={"provider": spec.provider},
    )

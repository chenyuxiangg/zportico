"""agent.graph：主 Agent 监督者（图控制器）。

M2：工具循环里推进图。M3：`graph_dispatch`/`graph_advance` 派发子 Agent，
装载 skill / model / reasoning_effort，复盘取全链路过程。
M4：`subgraph` 节点递归执行、门控 settle/defer、`graph_ask_user`、图事件。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import uuid4

from portico_agent_graph_service import GraphService

from portico.kernel.graph import (
    MCP_RUNTIME_CAPABILITY,
    GraphRun,
    GraphRunError,
    NodeStatus,
    NodeType,
)
from portico.kernel.prompt import (
    build_prompt_plan,
    build_runtime_context_block,
    resolve_approval_mode,
)
from portico.kernel.tooling import (
    SKILLS_CAPABILITY,
    TOOL_RUNTIME_CAPABILITY,
    ToolResult,
    ToolSpec,
)
from portico.kernel.types import (
    CanonicalRequest,
    ContentPart,
    Item,
    RequestContext,
    SamplingParams,
    StreamEvent,
    SystemBlock,
    ToolDef,
    Usage,
)

PLUGIN_ID = "agent.graph"

#: 子 Agent 的权限声明：范围在派发时固定，审批类操作一律自动拒绝。
DELEGATION_SCOPE = (
    "你是被派发的子 Agent：权限范围在派发时固定，无法在本会话内扩大；"
    "需要人工审批的操作会被自动拒绝。遇到被拒绝的操作不要重试，"
    "把限制写进最终回复，交给主 Agent 处理。"
)

GRAPH_TOOL_PROMPTS: dict[str, str] = {
    "graph_activate": "## graph_activate\nActivate a Ready graph node; never skip Ready/edge rules.",
    "graph_advance": "## graph_advance\nAdvance all Ready nodes in graph order and return the dispatched set.",
    "graph_complete": "## graph_complete\nComplete a Running node with a JSON output that downstream nodes can consume.",
    "graph_fail": "## graph_fail\nMark a node Failed with an explicit error; do not hide tool failures.",
    "graph_skip": "## graph_skip\nSkip a node only when the graph definition permits it; record the reason.",
    "graph_write_edge": "## graph_write_edge\nWrite a new edge only when the graph rules allow dynamic routing.",
    "graph_snapshot": "## graph_snapshot\nReturn the current graph snapshot for inspection.",
    "graph_read_node_input": "## graph_read_node_input\nRead a node's mapped input before executing it.",
    "graph_human": "## graph_human\nPause a node for human approval/answer and wait for the decision endpoint.",
    "graph_ask_user": "## graph_ask_user\nAsk the user a clarifying question and suspend the node.",
    "graph_dispatch": "## graph_dispatch\nDispatch a Ready node as a child agent with its mapped input.",
    "graph_rework": "## graph_rework\nRequest another attempt for a node when its output is insufficient.",
}

#: 并发派发上限（设计 §7.6：无依赖就绪节点并发，上限 8）。
MAX_CONCURRENCY = 8


class NodeTimeout(Exception):
    """子 Agent 执行超过节点 `timeout_ms`。"""


class BudgetExceeded(Exception):
    """图级预算（max_tokens / max_cost）超限。"""


async def _drain(agen: Any) -> list[StreamEvent]:
    return [event async for event in agen]


def _sum_usage(events: list[StreamEvent]) -> Usage:
    total = Usage()
    for event in events:
        if event.type != "usage" or event.usage is None:
            continue
        total = Usage(
            input_tokens=total.input_tokens + event.usage.input_tokens,
            output_tokens=total.output_tokens + event.usage.output_tokens,
            reasoning_tokens=total.reasoning_tokens + event.usage.reasoning_tokens,
            cost_usd=(total.cost_usd or 0.0) + (event.usage.cost_usd or 0.0),
        )
    return total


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
    _def("graph_read_node_input", "读取某节点聚合后的入边输入（按 to_port 组装）。", _NODE_PARAMS),
    _def("graph_activate", "激活一个已就绪节点（Ready→Running）。未就绪会被内核拒绝。", _NODE_PARAMS),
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
        "graph_rework",
        "返工：重置节点及其下游，重新执行（修正上游后让 defer 的下游重跑）。",
        _NODE_PARAMS,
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
    # graph_human 不再走工具审批：它要的是「这个节点等人工结论」，不是
    # 「准不准执行这条命令」。挂在审批上会让同一个人工决策点两下（先批准工具、
    # 再决定节点），第一下对用户没有任何决策含义。
    _def(
        "graph_human",
        "挂起节点等待人工决策（Pending→WaitingHuman）。节点直接进入等待态，"
        "用户在图面板上给出结论（采纳/驳回）后继续。",
        _NODE_PARAMS,
        requires_approval=False,
    ),
    _def(
        "graph_ask_user",
        "向用户提出澄清问题并挂起节点（WaitingHuman）；用户回答经决策端点回填为该节点产出。",
        {
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "question": {"type": "string"},
            },
            "required": ["node_id", "question"],
            "additionalProperties": False,
        },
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
        "写边 graph_write_edge；等人工 graph_human；澄清 graph_ask_user。不要绕图或跳序。",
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
        node_id_ for node_id_, state in run.node_states.items() if state.status is NodeStatus.Ready
    ]
    return {
        "node_id": node_id,
        "status": run.node_states[node_id].status.value,
        "deliveries": [
            {"edge_id": d.edge_id, "to_node": d.to_node, "to_port": d.to_port} for d in deliveries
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


def _handle_ask_user(run: GraphRun, arguments: dict[str, Any]) -> Any:
    node_id = _require_str(arguments, "node_id")
    question = _require_str(arguments, "question")
    state = run.wait_human(node_id)
    state.question = question
    return {"node_id": node_id, "question": question, "status": state.status.value}


def _handle_rework(run: GraphRun, arguments: dict[str, Any]) -> Any:
    node_id = _require_str(arguments, "node_id")
    state = run.rework(node_id)
    return {"node_id": node_id, "status": state.status.value, "run_status": run.status.value}


_HANDLERS = {
    "graph_snapshot": _handle_snapshot,
    "graph_read_node_input": _handle_read_node_input,
    "graph_activate": _handle_activate,
    "graph_complete": _handle_complete,
    "graph_fail": _handle_fail,
    "graph_skip": _handle_skip,
    "graph_rework": _handle_rework,
    "graph_write_edge": _handle_write_edge,
    "graph_human": _handle_human,
    "graph_ask_user": _handle_ask_user,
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
        """注入 graph 系统块 + 图控制工具。"""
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

    def decide_human(
        self,
        session_id: str,
        node_id: str,
        *,
        approved: bool,
        answer: str | None = None,
    ) -> dict[str, Any]:
        """人工决策端点：WaitingHuman → Completed / Cancelled 并落库（可回填答案）。"""
        run = self._run(session_id)
        state = run.decide_human(node_id, approved=approved, answer=answer)
        self._service.save_run(session_id, run)
        self._emit(
            "graph.node.human_decided",
            {"session_id": session_id, "node_id": node_id, "approved": approved},
        )
        return {
            "node_id": node_id,
            "status": state.status.value,
            "run_status": run.status.value,
            "output": state.output,
        }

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
        return ToolResult(
            value=result,
            meta={"tool": name, "run_status": run.status.value, "graph": run.snapshot()},
        )

    # ---- 子 Agent / 子图派发 ----

    async def _dispatch_tool(self, session_id: str, arguments: dict[str, Any]) -> ToolResult:
        node_id = _require_str(arguments, "node_id")
        instruction = arguments.get("instruction")
        result = await self._dispatch(session_id, node_id, instruction)
        return ToolResult(
            value=result,
            meta={
                "tool": "graph_dispatch",
                "node_id": node_id,
                "graph": self._run(session_id).snapshot(),
            },
        )

    async def _advance_tool(self, session_id: str) -> ToolResult:
        run = self._run(session_id)
        targets = [
            node_id
            for node_id in run.graph.node_order
            if run.node_states[node_id].status is NodeStatus.Ready
            and run.graph.nodes[node_id].type not in (NodeType.enter, NodeType.end)
        ]
        if not targets:
            return ToolResult(
                value={"dispatched": [], "run_status": run.status.value},
                meta={"tool": "graph_advance", "count": 0},
            )
        # 先串行激活（同一 run 单线程，避免在 await 间互相踩状态），再并发派发子 Agent。
        states = {node_id: run.activate(node_id) for node_id in targets}
        semaphore = asyncio.Semaphore(MAX_CONCURRENCY)

        async def dispatch_one(node_id: str) -> Any:
            async with semaphore:
                return await self._execute_activated(
                    run, session_id, node_id, states[node_id], None
                )

        outputs = await asyncio.gather(*(dispatch_one(node_id) for node_id in targets))
        results: list[dict[str, Any]] = []
        for node_id, output in zip(targets, outputs, strict=True):
            if run.node_states[node_id].status is NodeStatus.Running:
                run.complete(node_id, output)
            results.append({"node_id": node_id, "status": run.node_states[node_id].status.value})
        self._service.save_run(session_id, run)
        self._emit(
            "graph.run.settled",
            {"session_id": session_id, "run_status": run.status.value, "count": len(results)},
        )
        return ToolResult(
            value={"dispatched": results, "run_status": run.status.value},
            meta={"tool": "graph_advance", "count": len(results), "graph": run.snapshot()},
        )

    async def _dispatch(
        self, session_id: str, node_id: str, instruction: str | None
    ) -> dict[str, Any]:
        if self._runtime is None:
            raise GraphRunError("图控制器未绑定运行时，无法派发子 Agent")
        run = self._run(session_id)
        await self._execute_node_inline(run, session_id, node_id, instruction)
        self._service.save_run(session_id, run)
        if run.is_complete():
            self._emit(
                "graph.run.completed",
                {"session_id": session_id, "run_status": run.status.value},
            )
        return {
            "node_id": node_id,
            "status": run.node_states[node_id].status.value,
            "output": run.node_states[node_id].output,
            "deliveries": [],
            "ready_next": [
                nid for nid, s in run.node_states.items() if s.status is NodeStatus.Ready
            ],
        }

    async def _execute_node_inline(
        self, run: GraphRun, session_id: str, node_id: str, instruction: str | None
    ) -> Any:
        """在给定 run 上执行一个节点（不落库；由调用方负责持久化）。"""
        state = run.activate(node_id)
        self._emit("graph.node.activated", {"session_id": session_id, "node_id": node_id})
        try:
            output = await self._execute_activated(run, session_id, node_id, state, instruction)
        except NodeTimeout:
            run.timeout(node_id)
            self._emit(
                "graph.node.timeout",
                {"session_id": session_id, "node_id": node_id, "status": "TimedOut"},
            )
            return None
        except BudgetExceeded as exc:
            run.abort_budget(node_id, str(exc))
            self._emit(
                "graph.budget_exceeded",
                {"session_id": session_id, "node_id": node_id, "detail": str(exc)},
            )
            return None
        run.complete(node_id, output)
        self._emit(
            "graph.node.completed",
            {"session_id": session_id, "node_id": node_id, "status": "Completed"},
        )
        return output

    async def _execute_activated(
        self, run: GraphRun, session_id: str, node_id: str, state: Any, instruction: str | None
    ) -> Any:
        """在已激活（Running）的节点上执行实际工作。"""
        node = run.graph.nodes[node_id]
        if node.type is NodeType.subgraph:
            return await self._run_subgraph(session_id, run, node, state, instruction)
        if node.type is NodeType.enter or node.type is NodeType.end:
            return state.input
        return await self._call_subagent(session_id, run, node, state, instruction)

    async def _call_subagent(
        self,
        session_id: str,
        run: GraphRun,
        node: Any,
        state: Any,
        instruction: str | None,
    ) -> Any:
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
        timeout_s = max(0.001, node.timeout_ms / 1000)
        try:
            events = await asyncio.wait_for(
                _drain(self._runtime.stream_chat(child, rc)), timeout=timeout_s
            )
        except TimeoutError:
            raise NodeTimeout(node.id) from None
        run.add_usage(_sum_usage(events))
        if run.budget_exceeded():
            raise BudgetExceeded(
                f"tokens={run.usage.input_tokens + run.usage.output_tokens} "
                f"cost={run.usage.cost_usd or 0.0}"
            )
        return _collect_output(events)

    async def _run_subgraph(
        self,
        session_id: str,
        parent_run: GraphRun,
        node: Any,
        parent_state: Any,
        instruction: str | None,
    ) -> Any:
        child_graph = self._service.get_model(node.graph or "")
        if child_graph is None:
            raise GraphRunError(f"子图 {node.graph} 不存在")
        child_run = GraphRun(child_graph)
        entry_input = _map_input(node, parent_state.input)
        await self._drive(child_run, session_id, entry_input, instruction)
        end_input = _aggregate_end(child_run)
        return _map_output(node, end_input)

    async def _drive(
        self,
        run: GraphRun,
        session_id: str,
        entry_input: dict[str, Any],
        instruction: str | None,
    ) -> None:
        enter_id = run.graph.entry_points[0]
        run.activate(enter_id)
        run.complete(enter_id, entry_input)
        guard = 0
        while not run.is_complete() and guard < 1000:
            guard += 1
            actionable = [
                node_id
                for node_id in run.graph.node_order
                if run.node_states[node_id].status is NodeStatus.Ready
            ]
            if not actionable:
                break
            for node_id in actionable:
                if run.node_states[node_id].status is not NodeStatus.Ready:
                    continue
                await self._execute_node_inline(run, session_id, node_id, instruction)

    def _build_child_request(
        self, session_id: str, node: Any, state: Any, user_text: str
    ) -> CanonicalRequest:
        token = uuid4().hex[:8]
        conversation_id = f"{session_id}/node/{node.id}/{state.attempt}-{token}"
        workspace = self._session_workspace.get(session_id)
        node_tools = [_tool_to_def(spec) for spec in self._child_tool_specs(node, session_id)]
        runtime_config = getattr(self._runtime, "config", None)
        approval_mode = str(
            getattr(getattr(runtime_config, "agent", None), "approval_mode", "manual")
        )
        approval_tools = [tool.name for tool in node_tools if tool.requires_approval]
        # 子 Agent 也走同一套 DSH 式 prompt：identity/persona/tool guidance +
        # runtime/instructions user context，然后叠加节点步骤与技能。
        plan = build_prompt_plan(
            workspace=workspace,
            tools=[tool.name for tool in node_tools],
            approval_mode=resolve_approval_mode(self._runtime, session_id),
            approval_tools=approval_tools,
        )
        registry = getattr(self._runtime, "system_prompt", None)
        if registry is not None:
            assembly = registry.assemble(
                tools=node_tools,
                context={
                    "workspace": workspace,
                    "model": node.model,
                    # 工具集由 tools 参数给出，assemble 自己填 ctx 的 tools/tool_names/
                    # tools_known；空列表表示「这个节点明确没有工具」。
                },
            )
            base_blocks = assembly.sections
            node_tools = assembly.tools
        else:
            base_blocks = plan.system_blocks
        runtime_block = build_runtime_context_block(
            workspace,
            [tool.name for tool in node_tools],
            approval_mode=approval_mode,
            approval_tools=approval_tools,
        )
        if runtime_block is not None:
            base_blocks = [*base_blocks, runtime_block]
        blocks = [
            *base_blocks,
            SystemBlock(name="node_step", text=node.step, order=40, source=PLUGIN_ID),
        ]
        skill_body = self._load_skill(session_id, node.skill)
        if skill_body:
            blocks.append(
                SystemBlock(name="node_skill", text=skill_body, order=41, source=PLUGIN_ID)
            )
        blocks.append(
            SystemBlock(name="delegation_scope", text=DELEGATION_SCOPE, order=42, source=PLUGIN_ID)
        )
        params = SamplingParams(reasoning_effort=node.reasoning_effort)
        metadata: dict[str, Any] = {"node_id": node.id}
        if workspace:
            metadata["workspace"] = workspace
        instruction_items = [
            item
            for item in plan.context_items
            if not item.text().startswith("Current runtime context")
        ]
        items = [
            *instruction_items,
            Item(
                type="message",
                role="user",
                content=[ContentPart(type="text", text=user_text)],
            ),
        ]
        return CanonicalRequest(
            id=f"{session_id}:{node.id}:{token}",
            trace_id=f"{session_id}:{node.id}:{token}",
            conversation_id=conversation_id,
            model=node.model or self._session_model.get(session_id, ""),
            items=items,
            system_blocks=blocks,
            params=params,
            tools=node_tools,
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

    def _child_tool_specs(self, node: Any, session_id: str = "") -> list[ToolSpec]:
        """子 Agent 工具集：工具运行时里除图控制工具外的全部工具 + 节点允许的 MCP 工具。"""
        caps = getattr(self._runtime, "capabilities", None)
        mcp_specs: list[ToolSpec] = []
        mcp_runtime = caps.get(MCP_RUNTIME_CAPABILITY) if caps is not None else None
        if mcp_runtime is not None and node.mcp is not None:
            try:
                mcp_specs = list(mcp_runtime.resolve(node.mcp.servers, node.mcp.allow))
            except Exception:  # noqa: BLE001 - MCP 不可用不应中断派发
                mcp_specs = []
        allowed_mcp = {spec.name for spec in mcp_specs}
        specs: list[ToolSpec] = []
        tool_runtime = caps.get(TOOL_RUNTIME_CAPABILITY) if caps is not None else None
        if tool_runtime is not None:
            try:
                candidates = tool_runtime.list_tools(session_id)
            except TypeError:  # 兼容只实现无参 list_tools 的外部运行时
                candidates = tool_runtime.list_tools()
            for spec in candidates:
                if spec.provider == PLUGIN_ID:
                    continue  # 图控制工具只给主 Agent
                if spec.name.startswith("mcp__") and spec.name not in allowed_mcp:
                    continue
                specs.append(spec)
        present = {spec.name for spec in specs}
        for spec in mcp_specs:
            if spec.name not in present:
                specs.append(spec)
        return specs

    def _mcp_tools(self, node: Any) -> list[ToolDef]:
        """按节点 `mcp: {servers, allow}` 解析 MCP 工具，挂到子 Agent 工具集。"""
        if node.mcp is None:
            return []
        caps = getattr(self._runtime, "capabilities", None)
        runtime = caps.get(MCP_RUNTIME_CAPABILITY) if caps is not None else None
        if runtime is None:
            return []
        try:
            specs = runtime.resolve(node.mcp.servers, node.mcp.allow)
        except Exception:  # noqa: BLE001 - MCP 不可用不应中断派发
            return []
        return [_tool_to_def(spec) for spec in specs]

    def _emit(self, name: str, payload: dict[str, Any]) -> None:
        events = getattr(self._runtime, "events", None)
        if events is None:
            return
        try:
            events.publish_nowait(name, payload)
        except Exception:  # noqa: BLE001 - 事件失败不影响主流程
            pass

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
        detail = (
            json.dumps(state.output, ensure_ascii=False)[:400]
            if state.output is not None
            else ""
        )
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


def _map_input(node: Any, parent_input: dict[str, Any]) -> dict[str, Any]:
    mapping = node.input_mapping or {}
    if not mapping:
        return dict(parent_input)
    mapped: dict[str, Any] = {}
    for parent_port, value in parent_input.items():
        target = mapping.get(parent_port)
        if target and "." in target:
            mapped[target.rpartition(".")[2]] = value
        else:
            mapped[parent_port] = value
    return mapped


def _aggregate_end(run: GraphRun) -> dict[str, Any]:
    end_id = next(
        node_id for node_id, node in run.graph.nodes.items() if node.type is NodeType.end
    )
    return dict(run.node_states[end_id].input or {})


def _map_output(node: Any, end_input: dict[str, Any]) -> Any:
    mapping = node.output_mapping or {}
    if not mapping:
        if set(end_input.keys()) == {"in"}:
            return end_input["in"]
        return end_input
    result: dict[str, Any] = {}
    for parent_port, target in mapping.items():
        child_port = target.rpartition(".")[2]
        if child_port in end_input:
            result[parent_port] = end_input[child_port]
    return result


def _tool_to_def(spec: ToolSpec) -> ToolDef:
    return ToolDef(
        name=spec.name,
        description=spec.description,
        parameters=spec.parameters,
        requires_approval=spec.requires_approval,
        vendor={"provider": spec.provider},
    )

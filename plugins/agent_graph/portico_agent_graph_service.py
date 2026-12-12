"""agent.graph：图引擎服务（图资产目录 + 会话绑定 + 运行态持久化/恢复）。

内核 `GraphRun` 负责纯状态机；本服务负责把它落到 SQLite，并在重启后按
`docs/design/zportico-with-graph.html` §9.4 的重入规则恢复。
"""

from __future__ import annotations

import json
from typing import Any

from portico_agent_graph_store import GraphStore

from portico.kernel.graph import (
    CompiledGraph,
    GraphDefinition,
    GraphLoadError,
    GraphRun,
    GraphRunError,
    NodeStatus,
    RunStatus,
    SideEffect,
    canonical_json,
    compile_graph,
    discover_graph_paths,
    graph_hash_of,
    validate,
)
from portico.kernel.types import Usage


class GraphService:
    """图资产目录 + 会话绑定 + 运行态持久化的门面。"""

    def __init__(self, store: GraphStore) -> None:
        self._store = store
        self._catalog: dict[str, CompiledGraph] = {}

    # ---- 图资产目录 ----

    def load_from_paths(self, paths: list[str]) -> list[str]:
        """按配置路径扫描 `.json` 图并注册（文件态）。"""
        if not paths:
            return []
        definitions = discover_graph_paths(paths)
        return [
            self.register_model(definition, source="file").graph_id
            for definition in definitions.values()
        ]

    def register_model(self, definition: GraphDefinition, *, source: str = "api") -> CompiledGraph:
        """校验并注册一张图（同 id 覆盖）。"""
        errors = validate(definition)
        if errors:
            raise GraphLoadError(errors)
        payload = canonical_json(definition)
        compiled = compile_graph(definition, graph_hash_of(definition), payload)
        self._catalog[compiled.graph_id] = compiled
        self._store.upsert_model(
            graph_id=compiled.graph_id,
            name=compiled.name,
            version=definition.version,
            dsl_json=payload,
            graph_hash=compiled.graph_hash,
            source=source,
        )
        return compiled

    def get_model(self, graph_id: str) -> CompiledGraph | None:
        compiled = self._catalog.get(graph_id)
        if compiled is not None:
            return compiled
        row = self._store.get_model(graph_id)
        if row is None:
            return None
        return self._compile_from_payload(row["dsl_json"], row["id"])

    def list_models(self) -> list[dict[str, Any]]:
        return self._store.list_models()

    def delete_model(self, graph_id: str) -> None:
        """从目录删除一张图资产（内存缓存 + 存储）。"""
        self._catalog.pop(graph_id, None)
        self._store.delete_model(graph_id)

    def _compile_from_payload(self, payload: str, graph_id: str) -> CompiledGraph:
        definition = GraphDefinition.model_validate(json.loads(payload))
        compiled = compile_graph(definition, graph_hash_of(definition), payload)
        self._catalog[graph_id] = compiled
        return compiled

    # ---- 会话绑定 ----

    def bind(self, session_id: str, graph_id: str) -> GraphRun:
        """会话绑定到图并创建运行态（持久化）。"""
        compiled = self.get_model(graph_id)
        if compiled is None:
            raise GraphRunError(f"图资产 {graph_id} 不存在")
        run = GraphRun(compiled)
        self._store.bind_session(
            session_id=session_id,
            graph_model_id=graph_id,
            graph_hash=compiled.graph_hash,
            dsl_json=compiled.dsl_json,
            status=run.status.value,
        )
        self.save_run(session_id, run)
        return run

    def run_for(self, session_id: str) -> GraphRun | None:
        """取会话运行态（含重启恢复）；未绑定返回 None。"""
        binding = self._store.get_binding(session_id)
        if binding is None:
            return None
        compiled = self._catalog.get(binding["graph_model_id"])
        if compiled is None:
            compiled = self._compile_from_payload(binding["dsl_json"], binding["graph_model_id"])
        return self._recover(compiled, binding)

    def snapshot(self, session_id: str) -> dict[str, Any] | None:
        run = self.run_for(session_id)
        return run.snapshot() if run is not None else None

    def unbind(self, session_id: str) -> None:
        self._catalog.pop(session_id, None)
        self._store.unbind_session(session_id)

    # ---- 持久化与恢复 ----

    def save_run(self, session_id: str, run: GraphRun) -> None:
        """把运行态整体落库（每次控制原语后调用）。"""
        self._store.save_node_states(session_id, run.node_states)
        self._store.save_edge_states(session_id, run.graph, run.edge_states)
        self._store.set_status(session_id, run.status.value)
        self._store.set_usage(
            session_id, json.dumps(run.usage.model_dump(mode="json"), ensure_ascii=False)
        )

    def _recover(self, compiled: CompiledGraph, binding: dict[str, Any]) -> GraphRun:
        session_id = binding["session_id"]
        run = GraphRun(compiled)
        for node_id, row in self._store.load_node_states(session_id).items():
            state = run.node_states.get(node_id)
            if state is None:
                continue
            state.status = NodeStatus(row["status"])
            state.attempt = int(row["attempt"])
            state.input = json.loads(row["input_json"] or "{}")
            state.output = json.loads(row["output_json"]) if row["output_json"] else None
            state.error = row["error"]
        # 恢复重入：Running → Ready；非幂等副作用 → WaitingHuman（等人工确认）。
        for node_id, state in run.node_states.items():
            if state.status is not NodeStatus.Running:
                continue
            node = compiled.nodes[node_id]
            state.status = (
                NodeStatus.WaitingHuman
                if node.side_effect is SideEffect.non_idempotent
                else NodeStatus.Ready
            )
        for index, row in self._store.load_edge_states(session_id).items():
            state = run.edge_states.get(index)
            if state is None:
                continue
            state.data = json.loads(row["data_json"]) if row["data_json"] else None
            state.delivered = bool(row["delivered"])
            state.verdict = json.loads(row["verdict_json"]) if row["verdict_json"] else None
        usage_json = binding.get("usage_json")
        if usage_json:
            run.usage = Usage.model_validate(json.loads(usage_json))
        run.status = RunStatus(binding["status"])
        return run

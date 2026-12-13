"""api.v1 图模型路由：图资产 CRUD / rescan / 会话绑定与运行态快照。

挂到 api.v1 的同一个 router 上（沿用其错误格式与鉴权依赖）。
语义见 `docs/design/zportico-with-graph.html` §8。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from portico.kernel.errors import InvalidRequest, NotFound
from portico.kernel.graph import (
    GRAPH_CONTROLLER_CAPABILITY,
    GRAPH_ENGINE_CAPABILITY,
    GraphDefinition,
    GraphLoadError,
)


def _engine(runtime: Any) -> Any:
    engine = runtime.capabilities.get(GRAPH_ENGINE_CAPABILITY)
    if engine is None:
        raise NotFound("图模型能力未启用")
    return engine


def _parse_definition(body: Any) -> GraphDefinition:
    try:
        return GraphDefinition.model_validate(body)
    except Exception as exc:  # noqa: BLE001 - pydantic ValidationError
        raise InvalidRequest(f"图定义结构非法：{exc}") from exc


def _summary(compiled: Any) -> dict[str, Any]:
    return {
        "id": compiled.graph_id,
        "name": compiled.name,
        "graph_hash": compiled.graph_hash,
        "node_count": compiled.node_count(),
        "edge_count": compiled.edge_count(),
        "review_injected": compiled.review_node is not None,
    }


def register_graph_routes(router: APIRouter, *, runtime: Any) -> None:
    """把图模型相关端点注册到 api.v1 的 router。"""

    @router.get("/graph-models", summary="图模型列表")
    async def list_graph_models() -> dict[str, Any]:
        return {"models": _engine(runtime).list_models()}

    @router.post("/graph-models", status_code=201, summary="注册图模型")
    async def create_graph_model(body: dict) -> dict[str, Any]:
        engine = _engine(runtime)
        definition = _parse_definition(body)
        try:
            compiled = engine.register_model(definition, source="api")
        except GraphLoadError as exc:
            raise InvalidRequest("；".join(exc.errors)) from exc
        return _summary(compiled)

    # 静态路径必须排在 {graph_id} 之前，否则 "rescan" 会被当成 id。
    @router.post("/graph-models/rescan", summary="重扫文件图")
    async def rescan_graph_models() -> dict[str, Any]:
        engine = _engine(runtime)
        agent = getattr(runtime.config, "agent", None)
        paths = list(getattr(agent, "graph_paths", []) or [])
        try:
            registered = engine.load_from_paths(paths)
        except GraphLoadError as exc:
            raise InvalidRequest("；".join(exc.errors)) from exc
        return {"registered": registered}

    @router.get("/graph-models/{graph_id}", summary="图模型详情")
    async def get_graph_model(graph_id: str) -> dict[str, Any]:
        compiled = _engine(runtime).get_model(graph_id)
        if compiled is None:
            raise NotFound(f"未知图模型：{graph_id}")
        return {
            **_summary(compiled),
            "dsl_json": compiled.dsl_json,
            "review_node": compiled.review_node,
            "nodes": list(compiled.node_order),
            "edges": [
                {
                    "id": edge.id,
                    "from": edge.from_node,
                    "to": edge.to_node,
                    "to_port": edge.to_port,
                }
                for edge in compiled.edges
            ],
        }

    @router.put("/graph-models/{graph_id}", summary="更新图模型")
    async def update_graph_model(graph_id: str, body: dict) -> dict[str, Any]:
        engine = _engine(runtime)
        if engine.get_model(graph_id) is None:
            raise NotFound(f"未知图模型：{graph_id}")
        definition = _parse_definition(body)
        if definition.id != graph_id:
            raise InvalidRequest("body.id 必须与路径 id 一致")
        try:
            compiled = engine.register_model(definition, source="api")
        except GraphLoadError as exc:
            raise InvalidRequest("；".join(exc.errors)) from exc
        return _summary(compiled)

    @router.delete("/graph-models/{graph_id}", summary="删除图模型")
    async def delete_graph_model(graph_id: str) -> dict[str, Any]:
        _engine(runtime).delete_model(graph_id)
        return {"deleted": graph_id}

    @router.post("/sessions/{session_id}/graph", summary="会话绑定图模型")
    async def bind_session_graph(session_id: str, body: dict) -> dict[str, Any]:
        graph_id = str(body.get("graph_model_id") or "").strip()
        if not graph_id:
            raise InvalidRequest("缺少 graph_model_id")
        engine = _engine(runtime)
        try:
            run = engine.bind(session_id, graph_id)
        except Exception as exc:  # noqa: BLE001 - 未知图/持久化错误统一转 400
            raise InvalidRequest(str(exc)) from exc
        return {
            "session_id": session_id,
            "graph_model_id": graph_id,
            "status": run.status.value,
        }

    @router.delete("/sessions/{session_id}/graph", summary="会话解绑图模型")
    async def unbind_session_graph(session_id: str) -> dict[str, Any]:
        _engine(runtime).unbind(session_id)
        return {"session_id": session_id, "unbound": True}

    @router.get("/sessions/{session_id}/graph", summary="会话图运行态快照")
    async def session_graph_snapshot(session_id: str) -> dict[str, Any]:
        snapshot = _engine(runtime).snapshot(session_id)
        if snapshot is None:
            raise NotFound(f"会话 {session_id} 未绑定图")
        return snapshot

    @router.post(
        "/sessions/{session_id}/graph/nodes/{node_id}/decision",
        summary="人工决策（graph_human / graph_ask_user 节点恢复，可回填答案）",
    )
    async def decide_graph_node(session_id: str, node_id: str, body: dict) -> dict[str, Any]:
        decision = str(body.get("decision") or "")
        if decision not in ("approved", "rejected"):
            raise InvalidRequest("decision 必须是 approved 或 rejected")
        controller = runtime.capabilities.get(GRAPH_CONTROLLER_CAPABILITY)
        if controller is None:
            raise NotFound("图控制器未启用")
        answer = body.get("answer")
        try:
            return controller.decide_human(
                session_id,
                node_id,
                approved=decision == "approved",
                answer=str(answer) if answer is not None else None,
            )
        except Exception as exc:  # noqa: BLE001 - 非 WaitingHuman 等统一转 400
            raise InvalidRequest(str(exc)) from exc

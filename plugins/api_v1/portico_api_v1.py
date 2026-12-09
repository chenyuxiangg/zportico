"""api.v1：网关的原生 REST + SSE 接口。

这个插件把网关的规范协议直接暴露成 HTTP，是客户端唯一的入口：

- REST：会话、消息、模型、插件、用量；
- SSE：`POST /chat/stream` 走 `stream_encoder` 能力，客户端断开即取消上游。

会话与消息落在插件自己的 SQLite 文件里（M0 只做线性追加，消息树在 M1）。
"""
from __future__ import annotations

import contextlib
import inspect
import json
import logging
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from portico_api_v1_store import SessionStore, new_id
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from portico import __version__
from portico.kernel.errors import GatewayError, InvalidRequest, NotFound
from portico.kernel.storage import migrate
from portico.sdk import (
    CanonicalRequest,
    ContentPart,
    Item,
    PluginBase,
    RequestContext,
    SamplingParams,
    ToolDef,
    Usage,
)

PREFIX = "/api/v1"
LOGGER = logging.getLogger("portico.plugin.api.v1")

# ---------- 通用小工具 ----------


def new_request_id() -> str:
    return new_id("req")


def new_trace_id() -> str:
    return new_id("trace")


def new_message_id() -> str:
    return new_id("msg")


def _sse_frame(event: str, data: dict[str, Any], event_id: int | None = None) -> bytes:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {payload}\n\n".encode()


def _sse_headers(request_id: str, generation_id: str | None = None) -> dict[str, str]:
    headers = {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "X-Portico-Request-Id": request_id,
    }
    if generation_id:
        headers["X-Portico-Generation-Id"] = generation_id
    return headers


def _error_response(exc: GatewayError, request_id: str | None) -> JSONResponse:
    rid = request_id or new_request_id()
    return JSONResponse(
        status_code=exc.status,
        content=exc.to_dict(rid),
        headers={"X-Portico-Request-Id": rid},
    )


def _format_validation_error(exc: RequestValidationError) -> str:
    parts = []
    for item in exc.errors():
        location = ".".join(str(x) for x in item.get("loc", ()))
        parts.append(f"{location}: {item.get('msg')}")
    return "请求参数非法：" + "；".join(parts) if parts else "请求参数非法"


def _aggregate_rows(rows: list[Any], group_by: str) -> dict[str, Any]:
    """把计量明细按 group_by 聚合成 {items, totals}。"""
    fields = ("input_tokens", "output_tokens", "reasoning_tokens", "cached_tokens")
    groups: dict[str, dict[str, Any]] = {}
    totals: dict[str, Any] = {
        "requests": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "cached_tokens": 0,
        "cost_usd": 0.0,
    }
    for row in rows:
        row = row if isinstance(row, dict) else row.model_dump()
        key = str(row.get(group_by) or "unknown")
        bucket = groups.setdefault(
            key,
            {
                "requests": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "cached_tokens": 0,
                "cost_usd": 0.0,
            },
        )
        usage = row.get("usage") or {}
        if not isinstance(usage, dict):
            usage = usage.model_dump() if hasattr(usage, "model_dump") else {}
        bucket["requests"] += 1
        totals["requests"] += 1
        for field in fields:
            value = int(usage.get(field) or row.get(field) or 0)
            bucket[field] += value
            totals[field] += value
        cost = row.get("cost_usd")
        if cost is None:
            cost = usage.get("cost_usd")
        cost = float(cost or 0.0)
        bucket["cost_usd"] = round(bucket["cost_usd"] + cost, 10)
        totals["cost_usd"] = round(totals["cost_usd"] + cost, 10)
    items = [{group_by: key, **values} for key, values in sorted(groups.items())]
    return {"items": items, "totals": totals}


def _normalize_summary(raw: Any, group_by: str) -> dict[str, Any]:
    if isinstance(raw, dict):
        totals = dict(raw.get("totals") or {})
        items = raw.get("items")
        if items is None:
            # meter 能力的标准形状是 groups[{key, ...}]（见 meter.sqlite），映射成对外的 items
            groups = raw.get("groups")
            if groups is None:
                return {"items": [], "totals": totals}
            items = [
                {group_by: group.get("key"), **{k: v for k, v in group.items() if k != "key"}}
                for group in groups
                if isinstance(group, dict)
            ]
        return {"items": list(items), "totals": totals}
    if isinstance(raw, list):
        return _aggregate_rows(raw, group_by)
    return {"items": [], "totals": {}}


# ---------- 请求与响应模型 ----------


class SessionCreate(BaseModel):
    title: str | None = None
    model: str | None = None


class SessionPatch(BaseModel):
    title: str | None = None
    model: str | None = None


class ChatRequest(BaseModel):
    session_id: str | None = None
    model: str | None = None
    items: list[Item] = Field(default_factory=list)
    tools: list[ToolDef] = Field(default_factory=list)
    params: SamplingParams = Field(default_factory=SamplingParams)
    metadata: dict[str, Any] = Field(default_factory=dict)
    required_caps: list[str] = Field(default_factory=list)
    resume: bool = False
    generation_id: str | None = None
    last_event_id: int | None = None


class StopRequest(BaseModel):
    session_id: str | None = None


class PluginCounts(BaseModel):
    active: int = 0
    failed: int = 0


class HealthOut(BaseModel):
    status: str
    version: str
    plugins: PluginCounts


class ModelsOut(BaseModel):
    aliases: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    routing: dict[str, Any] = Field(default_factory=dict)
    default: str | None = None


class SessionOut(BaseModel):
    id: str
    title: str
    model: str | None = None
    created_at: str
    updated_at: str
    message_count: int = 0


class SessionListOut(BaseModel):
    items: list[SessionOut] = Field(default_factory=list)
    next_cursor: str | None = None


class MessageOut(BaseModel):
    id: str
    session_id: str
    parent_id: str | None = None
    role: str
    content: list[ContentPart] = Field(default_factory=list)
    usage: Usage | None = None
    status: str
    created_at: str


class MessageListOut(BaseModel):
    items: list[MessageOut] = Field(default_factory=list)
    next_cursor: str | None = None


class EventOut(BaseModel):
    """事件流里的一条记录。"""

    id: str
    session_id: str
    turn_id: str
    seq: int
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class EventListOut(BaseModel):
    items: list[EventOut] = Field(default_factory=list)
    next_cursor: str | None = None


class TurnOut(BaseModel):
    """一轮生成的事件流，用于回放。"""

    turn_id: str
    session_id: str
    events: list[EventOut] = Field(default_factory=list)


class PluginInfoOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    name: str = ""
    version: str = ""
    state: str = ""
    error: str | None = None
    provides: list[str] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)


class PluginListOut(BaseModel):
    items: list[PluginInfoOut] = Field(default_factory=list)


class UsageOut(BaseModel):
    items: list[dict[str, Any]] = Field(default_factory=list)
    totals: dict[str, Any] = Field(default_factory=dict)


class ErrorBody(BaseModel):
    error: dict[str, Any]


ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorBody, "description": "请求非法"},
    404: {"model": ErrorBody, "description": "资源不存在"},
    409: {"model": ErrorBody, "description": "状态冲突"},
    422: {"model": ErrorBody, "description": "参数校验失败"},
    501: {"model": ErrorBody, "description": "尚未实现"},
}


class UniformErrorRoute(APIRoute):
    """把所有异常都收敛成统一错误体 {error: {code, message, request_id}}。"""

    def get_route_handler(self):  # type: ignore[override]
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            request_id = getattr(request.state, "portico_request_id", None)
            try:
                return await original(request)
            except RequestValidationError as exc:
                return _error_response(
                    InvalidRequest(_format_validation_error(exc), status=422), request_id
                )
            except GatewayError as exc:
                return _error_response(exc, request_id)
            except HTTPException:
                raise  # 保留 FastAPI / Starlette 自己的状态码语义
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception("接口 %s 处理失败：%s", request.url.path, exc)
                return _error_response(GatewayError("网关内部错误"), request_id)

        return handler


async def _assign_request_id(request: Request) -> None:
    request.state.portico_request_id = new_request_id()


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    db_name: str = "api_v1.db"
    max_page_size: int = 200
    default_session_limit: int = 20
    default_message_limit: int = 100


class Plugin(PluginBase):
    """api.v1 插件：挂载 /api/v1 下的 REST 与 SSE 路由。"""

    config_model = Config

    def __init__(self) -> None:
        self._ctx: Any = None
        self._router: APIRouter | None = None
        self._store: SessionStore | None = None
        self._conn: sqlite3.Connection | None = None
        self._pending: dict[str, dict[str, Any]] = {}

    # ---------- 生命周期 ----------

    async def setup(self, ctx: Any) -> None:
        self._ctx = ctx
        self._router = self._build_router()
        # 先挂载：内核在 startup(app) 里先绑定应用再启动插件，这里拿不到应用就明确失败
        try:
            ctx.runtime.mount_endpoint(ctx.plugin_id, PREFIX, self._router)
        except RuntimeError as exc:
            raise RuntimeError(f"内核尚未绑定 ASGI 应用，无法挂载 {PREFIX}：{exc}") from exc

        conn = ctx.storage.sqlite(name=ctx.config.db_name)
        try:
            migrate(conn, ctx.plugin_id, Path(__file__).parent / "migrations")
        except Exception:
            conn.close()
            raise
        self._conn = conn
        self._store = SessionStore(conn)

        ctx.capabilities.provide("endpoint", self)
        ctx.events.subscribe("llm.completed", self._on_llm_completed)
        # 请求侧留痕：管线在 on_llm_pre 之后、真正发给模型之前发布的
        ctx.events.subscribe("request.bound", self._on_request_bound)
        # 压缩留痕：被裁掉的内容模型这一轮没看到，但要能查到
        ctx.events.subscribe("context.compacted", self._on_context_compacted)

    async def teardown(self) -> None:
        self._pending.clear()
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None
        self._store = None
        self._router = None

    def routes(self) -> list[tuple[str, Any]]:
        """endpoint 能力的接口：返回 [(prefix, router)]。"""
        return [(PREFIX, self._router)] if self._router is not None else []

    # ---------- 内部工具 ----------

    @property
    def store(self) -> SessionStore:
        if self._store is None:
            raise GatewayError("会话存储尚未初始化", code="not_ready", status=503)
        return self._store

    def _default_model(self) -> str | None:
        routing = self._ctx.runtime.registry.routing()
        return routing.default

    # ---------- 助手消息落库 ----------

    async def _on_llm_completed(self, name: str, payload: dict[str, Any]) -> None:
        """按 request_id 把助手消息写回会话（失败与取消也要落库）。"""
        request_id = str(payload.get("request_id") or "")
        pending = self._pending.pop(request_id, None)
        if pending is None:
            return
        content: list[dict[str, Any]] = []
        for item in payload.get("items") or []:
            if isinstance(item, dict) and item.get("type") == "message":
                content.extend(item.get("content") or [])
        usage = payload.get("usage")
        status = str(payload.get("status") or "completed")
        try:
            self.store.add_message(
                session_id=pending["session_id"],
                role="assistant",
                content=content,
                parent_id=pending.get("parent_id"),
                usage=usage,
                status=status,
                message_id=pending["message_id"],
            )
            self.store.touch_session(pending["session_id"])
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("写入助手消息失败：%s", exc)

    # ---------- 路由 ----------

    def _build_router(self) -> APIRouter:
        router = APIRouter(
            route_class=UniformErrorRoute,
            dependencies=[Depends(_assign_request_id)],
        )
        cfg: Config = self._ctx.config
        runtime = self._ctx.runtime

        @router.get("/health", response_model=HealthOut, summary="健康检查")
        async def health(request: Request) -> HealthOut:
            infos = runtime.plugin_infos()
            return HealthOut(
                status="ok",
                version=__version__,
                plugins=PluginCounts(
                    active=sum(1 for i in infos if i["state"] == "active"),
                    failed=sum(1 for i in infos if i["state"] == "failed"),
                ),
            )

        @router.get("/catalog", summary="模型目录（按厂商动态发现）")
        async def catalog(request: Request) -> dict[str, Any]:
            return runtime.catalog_snapshot()

        @router.post("/catalog/reload", summary="重新发现模型目录")
        async def reload_catalog(request: Request) -> dict[str, Any]:
            return await runtime.refresh_catalog()

        @router.get("/models", response_model=ModelsOut, summary="模型别名与路由")
        async def models(request: Request) -> ModelsOut:
            described = runtime.registry.describe()
            routing = described.get("routing") or {}
            return ModelsOut(
                aliases=described.get("aliases") or {},
                routing=routing,
                default=routing.get("default"),
            )

        @router.get("/sessions", response_model=SessionListOut, summary="会话列表")
        async def list_sessions(
            request: Request,
            cursor: str | None = Query(default=None, description="游标"),
            limit: int = Query(default=cfg.default_session_limit, ge=1, le=cfg.max_page_size),
        ) -> SessionListOut:
            items, next_cursor = self.store.list_sessions(cursor=cursor, limit=limit)
            return SessionListOut(items=items, next_cursor=next_cursor)

        @router.post(
            "/sessions",
            response_model=SessionOut,
            status_code=201,
            summary="新建会话",
            responses=ERROR_RESPONSES,
        )
        async def create_session(
            request: Request,
            body: SessionCreate,
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        ) -> SessionOut:
            del idempotency_key  # M0 忽略幂等键
            session = self.store.create_session(title=body.title, model=body.model)
            return SessionOut(**session)

        @router.get(
            "/sessions/{session_id}",
            response_model=SessionOut,
            summary="会话详情",
            responses=ERROR_RESPONSES,
        )
        async def get_session(request: Request, session_id: str) -> SessionOut:
            session = self.store.get_session(session_id)
            if session is None:
                raise NotFound(f"未知会话：{session_id}")
            return SessionOut(**session)

        @router.patch(
            "/sessions/{session_id}",
            response_model=SessionOut,
            summary="修改会话",
            responses=ERROR_RESPONSES,
        )
        async def patch_session(
            request: Request,
            session_id: str,
            body: SessionPatch,
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        ) -> SessionOut:
            del idempotency_key  # M0 忽略幂等键
            data = body.model_dump(exclude_unset=True)
            session = self.store.update_session(
                session_id,
                title=data.get("title"),
                model=data.get("model"),
                set_model="model" in data,
            )
            if session is None:
                raise NotFound(f"未知会话：{session_id}")
            return SessionOut(**session)

        @router.delete(
            "/sessions/{session_id}",
            status_code=204,
            summary="删除会话",
            responses=ERROR_RESPONSES,
        )
        async def delete_session(
            request: Request,
            session_id: str,
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        ) -> Response:
            del idempotency_key  # M0 忽略幂等键
            if not self.store.delete_session(session_id):
                raise NotFound(f"未知会话：{session_id}")
            return Response(status_code=204)

        @router.get(
            "/sessions/{session_id}/events",
            response_model=EventListOut,
            summary="会话事件流",
            responses=ERROR_RESPONSES,
        )
        async def list_events(
            request: Request,
            session_id: str,
            cursor: str | None = Query(default=None, description="游标"),
            limit: int = Query(default=200, ge=1, le=cfg.max_page_size),
        ) -> EventListOut:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            items, next_cursor = self.store.list_events(
                session_id=session_id, cursor=cursor, limit=limit
            )
            return EventListOut(items=[EventOut(**item) for item in items], next_cursor=next_cursor)

        @router.get(
            "/sessions/{session_id}/turns/{turn_id}",
            response_model=TurnOut,
            summary="一轮生成的事件流（回放）",
            responses=ERROR_RESPONSES,
        )
        async def get_turn(request: Request, session_id: str, turn_id: str) -> TurnOut:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            events = self.store.turn_events(session_id=session_id, turn_id=turn_id)
            if not events:
                raise NotFound(f"未知生成轮次：{turn_id}")
            return TurnOut(
                turn_id=turn_id,
                session_id=session_id,
                events=[EventOut(**item) for item in events],
            )

        @router.get(
            "/sessions/{session_id}/messages",
            response_model=MessageListOut,
            summary="会话消息",
            responses=ERROR_RESPONSES,
        )
        async def list_messages(
            request: Request,
            session_id: str,
            cursor: str | None = Query(default=None, description="游标"),
            limit: int = Query(default=cfg.default_message_limit, ge=1, le=cfg.max_page_size),
        ) -> MessageListOut:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            items, next_cursor = self.store.list_messages(
                session_id=session_id, cursor=cursor, limit=limit
            )
            return MessageListOut(items=items, next_cursor=next_cursor)

        @router.post(
            "/chat/stream",
            summary="对话流（SSE）",
            response_class=StreamingResponse,
            responses=ERROR_RESPONSES,
        )
        async def chat_stream(request: Request, body: ChatRequest) -> Response:
            return await self._chat_stream(request, body)

        @router.post(
            "/chat/stop",
            summary="停止生成",
            responses=ERROR_RESPONSES,
        )
        async def chat_stop(request: Request, body: StopRequest) -> Response:
            del body
            raise GatewayError(
                "停止生成将在 M1 实现", code="not_implemented", status=501
            )

        @router.get("/plugins", response_model=PluginListOut, summary="插件列表")
        async def list_plugins(request: Request) -> PluginListOut:
            return PluginListOut(items=[PluginInfoOut(**info) for info in runtime.plugin_infos()])

        @router.post(
            "/plugins/{plugin_id}/enable",
            response_model=PluginInfoOut,
            summary="启用插件",
            responses=ERROR_RESPONSES,
        )
        async def enable_plugin(request: Request, plugin_id: str) -> PluginInfoOut:
            info = await runtime.enable_plugin(plugin_id)
            return PluginInfoOut(**info)

        @router.post(
            "/plugins/{plugin_id}/disable",
            response_model=PluginInfoOut,
            summary="停用插件",
            responses=ERROR_RESPONSES,
        )
        async def disable_plugin(
            request: Request,
            plugin_id: str,
            force: bool = Query(default=False, description="是否级联停用依赖方"),
        ) -> PluginInfoOut:
            info = await runtime.disable_plugin(plugin_id, force=force)
            return PluginInfoOut(**info)

        @router.post(
            "/plugins/{plugin_id}/reload",
            response_model=PluginInfoOut,
            summary="重载插件（重读密钥）",
            responses=ERROR_RESPONSES,
        )
        async def reload_plugin(request: Request, plugin_id: str) -> PluginInfoOut:
            info = await runtime.reload_plugin(plugin_id)
            return PluginInfoOut(**info)

        @router.post(
            "/models/reload",
            response_model=ModelsOut,
            summary="重读模型注册表",
            responses=ERROR_RESPONSES,
        )
        async def reload_models(request: Request) -> ModelsOut:
            described = runtime.reload_models()
            routing = described.get("routing") or {}
            return ModelsOut(
                aliases=described.get("aliases") or {},
                routing=routing,
                default=routing.get("default"),
            )

        @router.get("/usage", response_model=UsageOut, summary="用量汇总", responses=ERROR_RESPONSES)
        async def usage(
            request: Request,
            since: str | None = Query(default=None, description="起始时间（ISO8601）"),
            until: str | None = Query(default=None, description="结束时间（ISO8601）"),
            group_by: str = Query(default="model", description="分组维度"),
        ) -> UsageOut:
            summary = await self._usage_summary(since=since, until=until, group_by=group_by)
            return UsageOut(
                items=summary.get("items") or [], totals=summary.get("totals") or {}
            )

        return router

    # ---------- 对话流 ----------

    async def _chat_stream(self, request: Request, body: ChatRequest) -> Response:
        runtime = self._ctx.runtime
        request_id = getattr(request.state, "portico_request_id", None) or new_request_id()
        encoder = self._ctx.capabilities.require("stream_encoder")

        session_id = (body.session_id or "").strip()
        if session_id:
            session = self.store.get_session(session_id)
            if session is None:
                raise NotFound(f"未知会话：{session_id}")
        else:
            session = self.store.create_session(title="", model=body.model)
            session_id = str(session["id"])

        generation_id = body.generation_id or f"{session_id}:{request_id}"

        if body.resume:
            return self._resume(request, encoder, generation_id, body, request_id)

        # 历史消息（本次请求之前落库的部分）+ 本次条目
        history = self.store.history_items(session_id)
        parent_id = self.store.last_message_id(session_id)
        first_user: Item | None = None
        for item in body.items:
            if item.type == "message" and item.role == "user":
                first_user = first_user or item
                message = self.store.add_message(
                    session_id=session_id,
                    role="user",
                    content=[part.model_dump() for part in item.content],
                    parent_id=parent_id,
                    status="completed",
                )
                parent_id = message["id"]
        if first_user is not None and not session.get("title"):
            text = first_user.text().strip()
            if text:
                self.store.update_session(session_id, title=text[:40])

        alias = body.model or session.get("model") or self._default_model()
        model = alias or ""
        items = [
            Item(
                type="message",
                role=entry["role"],
                content=[ContentPart(**part) for part in entry["content"]],
            )
            for entry in history
        ]
        items.extend(body.items)

        trace_id = new_trace_id()
        req = CanonicalRequest(
            id=request_id,
            trace_id=trace_id,
            conversation_id=session_id,
            model=model,
            items=items,
            tools=list(body.tools),
            params=body.params,
            stream=True,
            required_caps=set(body.required_caps),
            metadata=dict(body.metadata),
        )
        rc = RequestContext(
            request_id=request_id,
            trace_id=trace_id,
            client=request.headers.get("X-Portico-Client") or "web",
            endpoint="chat.stream",
            method="POST",
            path=request.url.path,
            conversation_id=session_id,
        )

        message_id = new_message_id()
        self._pending[request_id] = {
            "session_id": session_id,
            "message_id": message_id,
            "parent_id": parent_id,
        }

        events = runtime.stream_chat(req, rc)
        context = {
            "session_id": session_id,
            "message_id": message_id,
            "generation_id": generation_id,
            "alias": alias or None,
        }
        recorded = self._record_events(
            events,
            session_id=session_id,
            turn_id=generation_id,
            context=context,
            request_id=request_id,
        )
        try:
            frames = encoder.encode(recorded, generation_id=generation_id, context=context)
        except TypeError:  # 兼容不认 context 的编码器实现
            frames = encoder.encode(recorded, generation_id=generation_id)

        return StreamingResponse(
            self._sse_body(frames, recorded),
            status_code=200,
            headers=_sse_headers(request_id, generation_id),
        )

    async def _record_events(
        self,
        events: Any,
        *,
        session_id: str,
        turn_id: str,
        context: dict[str, Any],
        request_id: str,
    ) -> AsyncIterator[Any]:
        """把这一轮的语义事件写进事件流，再交给编码器。

        第 0 行是 turn.context：这一轮的上下文（消息、别名）与模型实际收到的请求摘要
        （系统块、工具定义、路由结果、消息内容）；之后每行对应一个 SSE 帧，
        seq 与帧 id 对齐，回放时按 seq 排序即可。
        """
        store = self.store
        pending = self._pending.get(request_id) or {}
        wrote_context = False

        def write_context() -> None:
            payload = {
                "session_id": session_id,
                "turn_id": turn_id,
                "message_id": context.get("message_id"),
                "alias": context.get("alias"),
                "request": pending.pop("bound", None),
                "compactions": pending.pop("compactions", []),
            }
            store.append_event(
                session_id=session_id, turn_id=turn_id, seq=0, type="turn.context", payload=payload
            )

        try:
            async for ev in events:
                if not wrote_context:
                    wrote_context = True
                    write_context()
                store.append_event(
                    session_id=session_id,
                    turn_id=turn_id,
                    seq=int(getattr(ev, "seq", 0) or 0),
                    type=str(getattr(ev, "type", "unknown")),
                    payload=ev.model_dump(exclude_none=True),
                )
                yield ev
        finally:
            if not wrote_context:
                write_context()
            close = getattr(events, "aclose", None)
            if close is not None:
                with contextlib.suppress(BaseException):
                    await close()

    def _on_request_bound(self, name: str, payload: dict[str, Any]) -> None:
        """收下管线发来的「模型这一轮实际收到什么」，写事件流时并进 turn.context。"""
        request_id = payload.get("request_id")
        if not request_id:
            return
        pending = self._pending.get(request_id)
        if pending is None:
            return
        pending["bound"] = payload.get("request")

    def _on_context_compacted(self, name: str, payload: dict[str, Any]) -> None:
        """收下压缩留痕：被裁掉的内容模型这一轮没看到，但用户要能查到。"""
        request_id = payload.get("request_id")
        if not request_id:
            return
        pending = self._pending.get(request_id)
        if pending is None:
            return
        records = pending.setdefault("compactions", [])
        records.append(
            {
                "trigger": payload.get("trigger"),
                "dropped_count": payload.get("dropped_count"),
                "kept_items": payload.get("kept_items"),
                "estimated_tokens_before": payload.get("estimated_tokens_before"),
                "estimated_tokens_after": payload.get("estimated_tokens_after"),
                "context_window": payload.get("context_window"),
                "dropped": payload.get("dropped") or [],
            }
        )

    def _resume(
        self,
        request: Request,
        encoder: Any,
        generation_id: str,
        body: ChatRequest,
        request_id: str,
    ) -> Response:
        last_event_id = body.last_event_id
        if last_event_id is None:
            raw = request.headers.get("Last-Event-ID")
            if raw is not None and raw.strip():
                try:
                    last_event_id = int(raw.strip())
                except ValueError as exc:
                    raise InvalidRequest(f"Last-Event-ID 非法：{raw}") from exc
        replay = getattr(encoder, "replay", None)
        frames = None
        if replay is not None and last_event_id is not None:
            frames = replay(generation_id, last_event_id)
        if frames is None:
            frame = _sse_frame(
                "error",
                {
                    "code": "stream_expired",
                    "message": "流缓冲已过期或生成不存在，请重新生成",
                    "retryable": False,
                },
                event_id=(last_event_id or 0) + 1,
            )
            return Response(
                content=frame,
                status_code=200,
                headers=_sse_headers(request_id, generation_id),
            )
        return Response(
            content=b"".join(frames),
            status_code=200,
            headers=_sse_headers(request_id, generation_id),
        )

    async def _sse_body(self, frames: Any, events: Any) -> AsyncIterator[bytes]:
        """把编码器输出成响应体；客户端断开时务必关闭编码器与上游生成器。"""
        try:
            async for chunk in frames:
                yield chunk
        finally:
            with contextlib.suppress(BaseException):
                await frames.aclose()
            close = getattr(events, "aclose", None)
            if close is not None:
                with contextlib.suppress(BaseException):
                    await close()

    # ---------- 用量 ----------

    async def _usage_summary(
        self, *, since: str | None, until: str | None, group_by: str
    ) -> dict[str, Any]:
        meter = self._ctx.capabilities.get("meter")
        if meter is None:
            raise GatewayError(
                "计量能力未启用，用量接口暂不可用", code="not_implemented", status=501
            )
        summary = getattr(meter, "summary", None)
        if summary is not None:
            try:
                raw = summary(since=since, until=until, group_by=group_by)
            except TypeError:
                raw = summary()
            if inspect.isawaitable(raw):
                raw = await raw
            return _normalize_summary(raw, group_by)
        query = getattr(meter, "query", None)
        if query is None:
            raise GatewayError(
                "计量能力未实现 summary 接口", code="not_implemented", status=501
            )
        try:
            rows = query(since=since, until=until, group_by=group_by)
        except TypeError:
            rows = query()
        if inspect.isawaitable(rows):
            rows = await rows
        return _aggregate_rows(list(rows or []), group_by)


__all__ = ["Plugin"]

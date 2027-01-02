"""api.v1：网关的原生 REST + SSE 接口。

这个插件把网关的规范协议直接暴露成 HTTP，是客户端唯一的入口：

- REST：会话、消息、模型、插件、用量；
- SSE：`POST /chat/stream` 走 `stream_encoder` 能力，客户端断开即取消上游。

会话与消息落在插件自己的 SQLite 文件里（M0 只做线性追加，消息树在 M1）。
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import inspect
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple
from urllib.parse import quote as _url_quote
from urllib.parse import unquote as _url_unquote

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from portico_api_v1_archive import SessionArchiveService
from portico_api_v1_attachments import (
    INLINE_IMAGE_MIMES,
    AttachmentStore,
    Limits,
    expand_items,
    has_attachment_refs,
)
from portico_api_v1_env import PROJECT_ENV_CAPABILITY, ProjectEnvCapability
from portico_api_v1_graph import register_graph_routes
from portico_api_v1_inbox import (
    EVENT_CLAIMED,
    EVENT_DISCARDED,
    EVENT_PROMOTED,
    EVENT_RELEASED,
    EVENT_SETTLED,
    EVENT_SPLICED,
    InboxProjectionError,
    SessionInbox,
)
from portico_api_v1_inbox import Claim as InboxClaimBatch
from portico_api_v1_log import project_model_selection
from portico_api_v1_mcp import register_mcp_routes
from portico_api_v1_policy import PROJECT_POLICY_CAPABILITY, ProjectPolicyService
from portico_api_v1_pricing import register_pricing_routes
from portico_api_v1_store import STATE_TURN, SessionStore, new_id, utcnow_iso
from portico_api_v1_trace import header_digest, is_slim, slim_request
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from starlette.exceptions import HTTPException

from portico import __version__
from portico.kernel.auth import (
    COOKIE_NAME,
    auth_enabled,
    auth_password,
    cookie_secure,
    is_authenticated,
    issue_session,
)
from portico.kernel.compaction import CHECKPOINT_KIND
from portico.kernel.config import normalize_extensions
from portico.kernel.context_surface import checkpoint_payload
from portico.kernel.envs import ProjectEnvService
from portico.kernel.errors import (
    AuthError,
    ClientOutdated,
    Conflict,
    GatewayError,
    InvalidRequest,
    NotFound,
    PermissionDenied,
    RateLimited,
)
from portico.kernel.fs import SENSITIVE_DIR_NAMES, WorkspaceFS, is_sensitive_path
from portico.kernel.graph import GRAPH_ENGINE_CAPABILITY
from portico.kernel.model_caps import capability_from_caps, effort_error
from portico.kernel.plugins import affected_plugin_ids
from portico.kernel.prompt import (
    INSTRUCTION_MAX_BYTES,
    ORDER_RUNTIME_CONTEXT,
    build_prompt_plan,
    resolve_approval_mode,
)
from portico.kernel.protocol import CHAT_PROTOCOL, MIN_CHAT_PROTOCOL
from portico.kernel.sandbox_policy import (
    EXTRA_ROOT_FIELDS,
    PROJECT_POLICY_FIELDS,
    ProjectPolicyError,
    effective_policy,
    inherited_values,
    resolved_values,
    validate_project_policy,
)
from portico.kernel.settings import SettingsError
from portico.kernel.storage import migrate
from portico.kernel.stream_compact import StreamPacker
from portico.kernel.tooling import (
    SKILLS_CAPABILITY,
    TOOL_RUNTIME_CAPABILITY,
    ApprovalDecision,
    HumanInput,
    ToolApproval,
    ToolCall,
    ToolErrorCode,
    ToolResult,
    ToolSpec,
    close_dangling_calls,
    pending_calls,
)
from portico.kernel.types import InboxClaim, StreamEvent, SystemBlock
from portico.kernel.worktree import WorktreeConflict, WorktreeError, WorktreeService
from portico.sdk import (
    CanonicalRequest,
    ContentPart,
    Deployment,
    Item,
    PluginBase,
    RequestContext,
    SamplingParams,
    ToolDef,
    Usage,
)

PREFIX = "/api/v1"
PLUGIN_ID = "api.v1"
LOGGER = logging.getLogger("portico.plugin.api.v1")

#: 技能包上传上限（与 skills 插件的 UPLOAD_MAX_BYTES 一致；这里先按字节短路，别读完再拒）。
SKILL_UPLOAD_MAX_BYTES = 5 * 1024 * 1024

#: 用户没管审批就发了新消息时，悬空的工具调用收口成这句话。
DANGLING_REASON = "这次工具调用没有等到确认，已取消。"
#: 内置提问工具名（与 `tool.runtime` 的 `ASK_USER_TOOL` 同名）。审批与提问是两条
#: 通道：悬空的提问不能按「审批取消」收口，否则界面上一条问题会显示成审批被取消。
ASK_USER_TOOL = "ask_user"
#: 提问没等到回答就被新消息顶掉时，回灌给模型的说明。
HUMAN_INPUT_CANCELLED_REASON = "这条提问没有等到回答就被新的消息顶掉了，已取消。"

#: 失败轮里「这不是活干完了，也不该让会话静默死掉」的一类。
#: `tool_call_markup`：模型把工具调用写成了正文，本轮没有结构化调用；
#: 上游瞬时故障：重来一次往往就好了。配置/落库/预算类失败不在此列——重试只会
#: 原样失败或者绕开预算，停在原地给人看更诚实。
_RECOVERABLE_TURN_FAILURES = frozenset(
    {"tool_call_markup", "upstream_error", "upstream_timeout", "rate_limited"}
)


def dangling_outcome(call: ToolCall) -> tuple[str, ToolErrorCode]:
    """悬空调用收口时的（说明, 错误码）：提问与审批分开报，别共用一条码。"""
    if call.name == ASK_USER_TOOL:
        return HUMAN_INPUT_CANCELLED_REASON, "HUMAN_INPUT_CANCELLED"
    return DANGLING_REASON, "APPROVAL_CANCELLED"


COMPACTION_PREAMBLE = (
    "This is an automatically generated checkpoint condensing an earlier span of the "
    "conversation to free up context. Treat the captured context as established background "
    "and build on it without restating it. Continue the task directly from the messages that follow."
)

#: 工具循环里后续各轮的请求留痕用这个序号起点：事件流的 seq 与 SSE 帧 id 对齐
#: （从 1 递增），这些行排在全部响应事件之后，按轮次升序，回放时不会打乱顺序。
LATE_EVENT_SEQ_BASE = 1_000_000
#: 轨迹事件（turn/step/tool）在轮末统一落库，seq 从这里往上排，避免与请求留痕撞号。
TRAJECTORY_SEQ_BASE = LATE_EVENT_SEQ_BASE + 1_000
#: 会话同步流的空闲心跳间隔（与 stream.sse 的 heartbeat_s 对齐）。
SYNC_HEARTBEAT_S = 15.0
#: 同步流每次从库里读的行数。
SYNC_CATCHUP_LIMIT = 500
#: `after` 落后超过这么多行就拒绝接流，让客户端先走分页补齐。
SYNC_LAG_THRESHOLD = 20_000
#: 一个附着读者的待发帧上限。超过说明客户端读得太慢：断开它（从同步流补齐），
#: 而不是把生成卡在一条写不动的连接上。
READER_QUEUE_LIMIT = 1_024
#: 启动对账补的助手条目正文。
INTERRUPTED_NOTICE = "（服务端重启，这一轮被中断。已完成的改动与工具结果都已保留；需要的话回复「继续」。）"
#: auto_resume=resume 时排给模型/会话的续跑消息（对齐 DSH 的 session-auto-resume）。
RESUME_NOTICE = (
    "服务端在上一轮执行中被重启。请继续之前的工作：先检查对话与工作区，"
    "确认哪些工具已经执行、哪些没有结果；不要重复已经完成的工具调用，"
    "从中断处接着做。"
)
#: 同步通道默认只推「对话可见」的事件；轨迹事件体量大且轮末才落库，
#: 历史缺口一律走 `/events` 分页补。
SYNC_DEFAULT_TYPES = (
    "start",
    "assistant.stream",
    "text.delta",
    "text.done",
    "reasoning.delta",
    "reasoning.done",
    "tool_call.delta",
    "tool_call.done",
    "tool.approval_required",
    "tool.human_input_required",
    "tool.start",
    "tool_result",
    "usage",
    "citation",
    "error",
    "end",
    "message.appended",
    "turn.cancelled",
    "approval.decided",
    "resume.claimed",
    "session.updated",
    "goal.updated",
    "compaction.applied",
    # 收件箱事件：队列变了要让其他设备刷新（界面按 state 区分排队/派发中）。
    EVENT_SPLICED,
    EVENT_CLAIMED,
    EVENT_SETTLED,
    EVENT_RELEASED,
    EVENT_DISCARDED,
    EVENT_PROMOTED,
)
#: 这些不是内核语义事件（`StreamEvent.type` 是 Literal），载荷原样透传。
SYNC_RAW_TYPES = frozenset(
    {
        "assistant.stream",
        "message.appended",
        "turn.cancelled",
        "approval.decided",
        "resume.claimed",
        "session.updated",
        "goal.updated",
        "compaction.applied",
        EVENT_SPLICED,
        EVENT_CLAIMED,
        EVENT_SETTLED,
        EVENT_RELEASED,
        EVENT_DISCARDED,
        EVENT_PROMOTED,
    }
)
#: 总线事件名 → 事件流类型（tool.completed 在轨迹里叫 tool.result）。
TURN_EVENT_TYPES = {
    "turn.start": "turn.start",
    "step.start": "step.start",
    "step.end": "step.end",
    "tool.call": "tool.call",
    "tool.completed": "tool.result",
    "turn.end": "turn.end",
}

@dataclass(eq=False)
class _TurnReader:
    """一个正在读这一轮的 HTTP 连接。"""

    queue: asyncio.Queue[bytes | None]
    overflow: bool = False


@dataclass
class _TurnStream:
    """一轮生成的「生成者」与「读者」分离后的运行态。

    生成跑在后台 task 里，HTTP 响应体只是读者；断连只减少读者，不取消生成。
    没有读者时**不缓冲任何帧**（只落盘），恢复走同步流按轮重放。
    """

    request_id: str
    session_id: str
    generation_id: str
    readers: set[_TurnReader] = dc_field(default_factory=set)
    finished: bool = False
    task: asyncio.Task[None] | None = None
    #: 最近一次 turn.progress 事件（轮次/工具数/写文件数）。
    progress: dict[str, Any] = dc_field(default_factory=dict)

    @property
    def detached(self) -> bool:
        """还在跑但一个读者都没有。"""
        return not self.finished and not self.readers

    def attach(self) -> _TurnReader:
        reader = _TurnReader(queue=asyncio.Queue())
        self.readers.add(reader)
        return reader

    def detach(self, reader: _TurnReader) -> None:
        self.readers.discard(reader)
        with contextlib.suppress(asyncio.QueueFull):
            reader.queue.put_nowait(None)

    def fanout(self, chunk: bytes) -> None:
        """把编码后的帧发给读者；没人看就直接丢（只落盘，不占内存）。"""
        for reader in list(self.readers):
            if reader.queue.qsize() >= READER_QUEUE_LIMIT:
                # 读得太慢：断开它，让客户端走同步流补齐，生成不背这个包袱。
                reader.overflow = True
                self.readers.discard(reader)
                with contextlib.suppress(asyncio.QueueFull):
                    reader.queue.put_nowait(None)
                continue
            reader.queue.put_nowait(chunk)

    def close(self) -> None:
        self.finished = True
        for reader in list(self.readers):
            with contextlib.suppress(asyncio.QueueFull):
                reader.queue.put_nowait(None)
        self.readers.clear()


class DetachedBudget:
    """`turn_budget` 能力：管线在每轮模型调用前问一句「这一轮还有人看吗」。

    没有读者（页面挂起/断网）时返回掉线预算；有读者时返回 None，用全局预算。
    掉线预算为 0 表示不额外收紧（用户自己决定，见设置页）。
    """

    def __init__(self, plugin: Any) -> None:
        self._plugin = plugin

    def detached_limits(self, req: CanonicalRequest) -> tuple[int, float] | None:
        run = self._plugin._runs_by_request.get(req.id)
        if run is None or not run.detached:
            return None
        agent = getattr(self._plugin._ctx.runtime.config, "agent", None)
        tokens = int(getattr(agent, "detached_max_turn_input_tokens", 0) or 0)
        cost = float(getattr(agent, "detached_max_turn_cost", 0.0) or 0.0)
        if tokens <= 0 and cost <= 0:
            return None
        return tokens, cost


class AutoResumeService:
    """重启恢复（对齐 DSH 的 session-auto-resume）：marker + settle + 恢复卡。"""

    def __init__(self, plugin: Any) -> None:
        self._plugin = plugin
        self.run_id: str | None = None
        self.started_at: str | None = None
        self.previous_settled = True
        self.items: list[dict[str, Any]] = []
        self._semaphore = asyncio.Semaphore(2)
        self._settle_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def _store(self) -> SessionStore:
        return self._plugin.store

    def _settle_after(self, settle_ms: int) -> None:
        async def run() -> None:
            if settle_ms > 0:
                await asyncio.sleep(settle_ms / 1000)
            self._store.set_meta("settled", "1")

        self._settle_task = asyncio.create_task(run())

    async def startup(self) -> None:
        """setup 时调用：读 settle 标志、扫描 marker、按策略排队/建恢复卡。"""
        previous = self._store.get_meta("settled")
        self.previous_settled = previous != "0"
        self._store.set_meta("settled", "0")
        agent = getattr(self._plugin._ctx.runtime.config, "agent", None)
        settle_ms = int(getattr(agent, "auto_resume_settle_ms", 60000) or 0)
        self._settle_after(settle_ms)

        policy = str(getattr(agent, "auto_resume", "ask") or "ask")
        if not self.previous_settled:
            policy = str(getattr(agent, "auto_resume_unsettled", "ask") or "ask")
        concurrency = max(1, int(getattr(agent, "auto_resume_concurrency", 2) or 2))
        self._semaphore = asyncio.Semaphore(concurrency)
        max_age = int(getattr(agent, "auto_resume_max_age_s", 86400) or 0)

        candidates = []
        for marker in self._store.list_resume_markers():
            session_id = str(marker["session_id"])
            turn_id = str(marker["turn_id"])
            if self._store.get_session(session_id) is None:
                self._store.delete_resume_marker(session_id)
                continue
            if not _recent_enough(str(marker.get("opened_at") or ""), max_age):
                self._store.delete_resume_marker(session_id)
                continue
            ends = [
                event
                for event in self._store.turn_events(session_id=session_id, turn_id=turn_id)
                if event["type"] == "turn.end"
            ]
            if ends:
                status = str(ends[-1]["payload"].get("status") or "")
                request_id = turn_id.rsplit(":", 1)[-1]
                if status in ("completed", "failed"):
                    self._store.delete_resume_marker(session_id)
                    continue
                if status == "cancelled" and self._store.has_user_cancel(session_id, request_id):
                    self._store.delete_resume_marker(session_id)
                    continue
            candidates.append(marker)

        if not candidates:
            return
        if policy == "off":
            for marker in candidates:
                self._store.delete_resume_marker(str(marker["session_id"]))
            return

        self.run_id = new_id("resume_run")
        self.started_at = utcnow_iso()
        self.items = [
            {
                "session_id": str(marker["session_id"]),
                "title": str(marker.get("title") or ""),
                "status": "awaiting-decision" if policy == "ask" else "queued",
                "error": None,
                "error_code": None,
            }
            for marker in candidates
        ]
        self._persist()
        if policy == "ask":
            for item in self.items:
                self._store.set_resume_marker_decision(item["session_id"], True)
            return
        for item in self.items:
            self._schedule_restore(item)

    def snapshot(self) -> dict[str, Any]:
        agent = getattr(self._plugin._ctx.runtime.config, "agent", None)
        limit = max(1, int(getattr(agent, "auto_resume_selection_limit", 10) or 10))
        items = [dict(item) for item in self.items if item["status"] != "dismissed"]
        earlier = [
            run
            for run in self._store.list_resume_runs(limit=6)
            if run["id"] != self.run_id
        ]
        return {
            "previous_run": (
                {
                    "id": self.run_id,
                    "started_at": self.started_at,
                    "previous_settled": self.previous_settled,
                }
                if self.run_id is not None
                else None
            ),
            "items": items[:limit],
            "total": len(items),
            "selection_limit": limit,
            "earlier_runs": earlier,
        }

    async def decide(
        self,
        *,
        resume: list[str],
        dismiss: list[str],
        resume_all: bool = False,
        dismiss_all: bool = False,
    ) -> dict[str, Any]:
        resume_ids = set(resume)
        dismiss_ids = set(dismiss)
        if resume_all:
            resume_ids.update(
                str(item["session_id"])
                for item in self.items
                if item["status"] in ("awaiting-decision", "failed")
            )
        if dismiss_all:
            dismiss_ids.update(
                str(item["session_id"])
                for item in self.items
                if item["status"] != "dismissed"
            )
        for item in self.items:
            session_id = str(item["session_id"])
            if session_id in dismiss_ids:
                if item["status"] not in ("dismissed",):
                    previous = str(item["status"])
                    item["status"] = "dismissed"
                    if previous != "resumed":
                        self._store.delete_resume_marker(session_id)
                continue
            if session_id in resume_ids and item["status"] in (
                "awaiting-decision",
                "failed",
            ):
                item["status"] = "queued"
                self._store.set_resume_marker_decision(session_id, False)
                self._schedule_restore(item)
        self._persist()
        return self.snapshot()

    def _schedule_restore(self, item: dict[str, Any]) -> None:
        task = asyncio.create_task(self._restore(item))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _restore(self, item: dict[str, Any]) -> None:
        session_id = str(item["session_id"])
        async with self._semaphore:
            item["status"] = "resuming"
            self._persist()
            try:
                if self._store.get_session(session_id) is None:
                    raise RuntimeError("session/not-found")
                self._plugin.inbox.enqueue(session_id, target="next_turn", text=RESUME_NOTICE)
                self._plugin._runner.kick(session_id)
                item["status"] = "resumed"
            except Exception as exc:  # noqa: BLE001 - 失败要留在恢复卡上
                item["status"] = "failed"
                item["error"] = str(exc)
                item["error_code"] = "resume_failed"
            self._persist()

    def _persist(self) -> None:
        if self.run_id is None:
            return
        with contextlib.suppress(Exception):
            self._store.update_resume_run(self.run_id, items=self.items)

    async def stop(self) -> None:
        if self._settle_task is not None and not self._settle_task.done():
            self._settle_task.cancel()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            with contextlib.suppress(BaseException):
                await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()


# ---------- 通用小工具 ----------


def new_request_id() -> str:
    return new_id("req")


def _recent_enough(created_at: str, max_age_s: int) -> bool:
    """中断轮是否在自动续跑的时间窗内；解析失败时按「不过滤」处理。"""
    if max_age_s <= 0 or not created_at:
        return True
    try:
        value = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return (datetime.now(UTC) - value).total_seconds() <= max_age_s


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


#: 写设置只允许走本机回环地址（网关还没有鉴权，auth 排在 M1）。
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}

#: 凭证只接受 `${secret:NAME}` 引用；明文一律拒绝。
_SECRET_REF_RE = re.compile(r"\$\{secret:([A-Za-z_][A-Za-z0-9_]*)\}")

#: 请求级超时的上限（秒）：再长就该让用户看到界面，而不是让连接挂着。
_MAX_REQUEST_TIMEOUT_S = 3600.0


class _ResolvedOverrides(NamedTuple):
    """请求级覆盖解析后的形状（凭证已是明文，交给管线后包进 SecretStr）。"""

    deployment: Deployment | None
    credentials: dict[str, SecretStr]
    timeout_s: float | None
    vendor: dict[str, Any]


def _host_name(host_header: str) -> str:
    host = (host_header or "").strip()
    if host.startswith("["):  # [::1]:8787
        return host.split("]", 1)[0].lstrip("[").lower()
    return host.rsplit(":", 1)[0].lower() if ":" in host else host.lower()


def _require_local_origin(request: Request) -> None:
    """写配置与密钥的端点只接受本机界面发来的请求。

    浏览器发起的跨站请求一定带 `Origin`，本机命令行（curl）不带——所以规则是：
    `Host` 必须是回环地址；带了 `Origin` 就必须与 `Host` 同源。
    """
    host = request.headers.get("host") or ""
    name = _host_name(host)
    # 登录鉴权开启且已登录时，允许从公网 Host 写设置；鉴权关闭/未登录仍只允许回环。
    if not (auth_enabled() and is_authenticated(request)):
        if name not in _LOOPBACK_HOSTS and not name.startswith("127."):
            raise PermissionDenied("写设置只允许通过本机回环地址访问（127.0.0.1 / localhost）")
    origin = request.headers.get("origin")
    if origin:
        expected = f"{request.url.scheme}://{host}"
        if origin.rstrip("/") != expected.rstrip("/"):
            raise PermissionDenied(f"跨站请求被拒绝：Origin {origin} 与 Host {host} 不一致")


async def _write_settings(runtime: Any, action: Any) -> SettingsWriteOut:
    """写盘 + 生效。写入器拒绝时原文件不变，这里翻译成 400。"""
    try:
        result = action(runtime.settings())
    except SettingsError as exc:
        raise InvalidRequest(str(exc)) from exc
    applied = await runtime.apply_settings()
    return SettingsWriteOut(write=result.to_dict(), applied=applied)


# ---------- 工作区校验（ADE M1-a） ----------


def resolve_allowed_roots(allowed_roots: list[str]) -> list[Path]:
    """把内核 `agent.allowed_roots` 展开成已解析的绝对路径列表。"""
    return [Path(r).expanduser().resolve() for r in allowed_roots if str(r).strip()]


def resolve_workspace(path: str, allowed_roots: list[str]) -> Path:
    """校验会话工作区：必须存在、是目录，且落在某个 allowed root 之内。

    工具与文件接口只认会话记录里这份规范化路径；模型与前端传来的路径
    到不了工具层（防止越权指定工作区外目录）。
    """
    if not path or not path.strip():
        raise InvalidRequest("工作区路径为空")
    target = Path(path).expanduser()
    resolved = target.resolve()
    for root in resolve_allowed_roots(allowed_roots):
        if resolved == root or root in resolved.parents:
            break
    else:
        raise InvalidRequest(
            f"工作区不在允许的目录范围内：{path}（allowed_roots：{allowed_roots or '未配置'}）"
        )
    if not resolved.is_dir():
        raise InvalidRequest(f"工作区不存在或不是目录：{path}")
    return resolved


def resolve_allowed_target(path: str, allowed_roots: list[str]) -> Path:
    """校验项目工作区路径：落在 allowed root 内，允许尚不存在（随后创建）。"""
    if not path or not path.strip():
        raise InvalidRequest("工作区路径为空")
    resolved = Path(path).expanduser().resolve()
    for root in resolve_allowed_roots(allowed_roots):
        if resolved == root or root in resolved.parents:
            break
    else:
        raise InvalidRequest(
            f"工作区不在允许的目录范围内：{path}（allowed_roots：{allowed_roots or '未配置'}）"
        )
    if resolved == root:
        raise InvalidRequest("项目工作区必须是 allowed root 下的子目录，不能是根目录本身")
    if is_sensitive_path(resolved):
        raise InvalidRequest(f"工作区路径不允许：{path}")
    return resolved


class _GitTimeout(InvalidRequest):
    """git 超时。与普通失败分开：镜像超时不再回退直连，否则等待时间翻倍。"""


async def _run_git(
    args: list[str],
    *,
    timeout_s: float = 300.0,
    config_args: list[str] | None = None,
) -> None:
    """运行 git 命令；失败时把 stderr 尾部带回 400。

    `config_args` 是插在子命令前的 `git -c` 参数（目前只用于镜像改写）。
    """
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
        # 容器里没有交互终端；首次连接接受 GitHub 新主机键，但拒绝变更后的键
        "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new",
    }
    command = ["git", *(config_args or []), *args]
    proc = await asyncio.create_subprocess_exec(
        *command,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.communicate()
        raise _GitTimeout(f"git 操作超时（{timeout_s:g}s）：{' '.join(args[:2])}") from None
    if proc.returncode != 0:
        lines = stderr.decode("utf-8", errors="replace").strip().splitlines()
        detail = lines[-8:] if lines else ["（git 无 stderr）"]
        raise InvalidRequest(f"git 操作失败：{' '.join(args[:2])}：{' / '.join(detail)}")


def _normalize_repo_url(repo_url: str) -> str:
    """比较 Git remote 用：SSH/HTTPS、大小写、.git 后缀都不应影响判定。"""
    value = repo_url.strip().rstrip("/").lower()
    if value.endswith(".git"):
        value = value[:-4]
    value = re.sub(r"^git@([^:]+):", r"https://\1/", value)
    value = re.sub(r"^ssh://git@", "https://", value)
    return value



def _github_https_url(repo_url: str) -> str | None:
    """把 GitHub 的 SSH 地址转成 HTTPS；非 GitHub SSH 返回 None。"""
    match = re.match(r"^git@github\.com:([^/]+/[^/]+?)(?:\.git)?$", repo_url.strip())
    if match:
        return f"https://github.com/{match.group(1)}.git"
    match = re.match(r"^ssh://git@github\.com/([^/]+/[^/]+?)(?:\.git)?$", repo_url.strip())
    if match:
        return f"https://github.com/{match.group(1)}.git"
    return None


_GITHUB_HTTPS_PREFIX = "https://github.com/"
_GITHUB_REPO_PATH = re.compile(r"^([^/]+/[^/]+?)(?:\.git)?/?$")


def _github_https_repo(repo_url: str) -> str | None:
    """GitHub 仓库的规范 HTTPS 地址：https / ssh 两种写法都收，非 GitHub 返回 None。"""
    url = (repo_url or "").strip()
    if url[: len(_GITHUB_HTTPS_PREFIX)].lower() == _GITHUB_HTTPS_PREFIX:
        match = _GITHUB_REPO_PATH.match(url[len(_GITHUB_HTTPS_PREFIX) :])
        return f"{_GITHUB_HTTPS_PREFIX}{match.group(1)}.git" if match else None
    return _github_https_url(url)


def _mirror_git_args(mirror: str) -> list[str]:
    """把 GitHub 地址改写到镜像的 `git -c` 参数；没配镜像返回空列表。

    用 `url.<镜像>.insteadOf` 而不是替换 origin：fetch/pull 走镜像，remote 里
    存的仍是 GitHub 原始地址，`git_push`（只认 github.com）不受影响。
    """
    base = (mirror or "").strip().rstrip("/")
    if not base:
        return []
    target = f"{base}/{_GITHUB_HTTPS_PREFIX}"
    return [
        "-c",
        f"url.{target}.insteadOf={_GITHUB_HTTPS_PREFIX}",
        "-c",
        f"url.{target}.insteadOf=git@github.com:",
        "-c",
        f"url.{target}.insteadOf=ssh://git@github.com/",
    ]


def _discard_partial_clone(workspace: Path) -> None:
    """清掉克隆失败/超时留下的半成品目录。

    `git clone` 被 SIGKILL 时来不及自清理；残留的 `.git` 会让下一次重试被误判成
    「已是 git 仓库」而走 fetch 分支，再白白超时一次。工作区是空的或原本不存在，
    所以清空内容不会丢用户数据。
    """
    if not workspace.is_dir():
        return
    for child in workspace.iterdir():
        with contextlib.suppress(OSError):
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink()


async def _restore_github_origin(workspace: Path, repo_url: str) -> None:
    """镜像克隆成功后把 origin 写回 GitHub 原始 HTTPS 地址（push 只认 github.com）。"""
    canonical = _github_https_repo(repo_url)
    if canonical is not None:
        await _run_git(["-C", str(workspace), "remote", "set-url", "origin", canonical])


def _clone_failed(repo_url: str, exc: InvalidRequest, mirror: str) -> InvalidRequest:
    """直连克隆失败的 400 文案：GitHub 且没配镜像时补一句怎么配镜像。"""
    hint = ""
    if _github_https_repo(repo_url) and not _mirror_git_args(mirror):
        hint = "（GitHub 直连慢/超时，可在服务端配置 agent.git_mirror 走镜像）"
    return InvalidRequest(
        f"无法拉取代码仓{hint}。GitHub 公开仓库请使用 HTTPS 地址；私有仓库请配置部署密钥。"
        f"\n{exc}"
    )


def _failure_meta(error: Any, *, status: str = "") -> dict[str, Any]:
    """失败/取消的一轮要写进消息 meta 的原因信息。

    界面靠它显示「这一轮为什么失败」——正文是空的，光有状态用户只看到
    「什么都没发生」。``meta.error`` 的形状与网关的错误体一致：
    ``{code, message, retryable}``。
    """
    detail = error if isinstance(error, dict) else {}
    code = str(detail.get("code") or "").strip()
    message = str(detail.get("message") or "").strip()
    if not code and not message:
        # 厂商没给原因时至少说清是哪种失败，别让界面空着。
        if status == "cancelled":
            return {"error": {"code": "cancelled", "message": "这一轮被取消了。", "retryable": True}}
        return {"error": {"code": "upstream_error", "message": "这一轮生成失败，没拿到结果。", "retryable": True}}
    return {
        "error": {
            "code": code or "upstream_error",
            "message": message or code,
            "retryable": bool(detail.get("retryable")),
        }
    }


def resolve_deferred_through(
    candidate: dict[str, Any], seqs: list[int]
) -> int | None:
    """把压缩候选的「压到第几条」映射成 `messages.seq`。

    历史条目自带 seq（用候选里的 `cutoff_seq_hint`）；本轮新产生的条目在轮末
    落库时才拿到 seq，按落库顺序（与 `turn.items` 一致）用 `seqs[ordinal]` 取。
    """
    try:
        index = int(candidate.get("cutoff_index"))
        start = int(candidate.get("new_items_start"))
    except (TypeError, ValueError):
        return None
    if index < start:
        hint = candidate.get("cutoff_seq_hint")
        return int(hint) if hint else None
    ordinal = index - start
    if 0 <= ordinal < len(seqs):
        return int(seqs[ordinal])
    return None


def _remember_seq(seqs: list[int], entry: Any) -> None:
    """记下一条落库条目的 seq（供延后落库把“第几条”映射成 seq）。"""
    if isinstance(entry, dict) and entry.get("seq") is not None:
        seqs.append(int(entry["seq"]))


async def _clone_repo(repo_url: str, workspace: Path, mirror: str = "") -> None:
    """克隆仓库：配了镜像就先走镜像（仅 GitHub），失败再回退直连。

    GitHub SSH 没有可用私钥时回退 HTTPS（公开仓库可直接用）。镜像只在成功时
    改写回 origin；超时不回退，免得堆出两个 300s 的等待。
    """
    # 镜像只对 GitHub 生效：别的远端照样直连，别为一次失败再重试一次
    mirror_args = _mirror_git_args(mirror) if _github_https_repo(repo_url) else []
    if mirror_args:
        try:
            await _run_git(["clone", "--", repo_url, str(workspace)], config_args=mirror_args)
        except _GitTimeout:
            raise
        except InvalidRequest as mirror_exc:
            LOGGER.warning("镜像克隆失败，回退直连：%s", mirror_exc)
            _discard_partial_clone(workspace)
        else:
            await _restore_github_origin(workspace, repo_url)
            return

    try:
        await _run_git(["clone", "--", repo_url, str(workspace)])
        return
    except InvalidRequest as first_exc:
        _discard_partial_clone(workspace)
        fallback = _github_https_url(repo_url)
        if fallback:
            try:
                await _run_git(["clone", "--", fallback, str(workspace)])
                return
            except InvalidRequest as https_exc:
                _discard_partial_clone(workspace)
                raise InvalidRequest(
                    "SSH 与 HTTPS 克隆都失败。公开仓库请改用 HTTPS 地址；"
                    "私有仓库请给容器挂载 SSH deploy key，或使用带凭据的 HTTPS 地址。"
                    f"\nSSH：{first_exc}\nHTTPS：{https_exc}"
                ) from https_exc
        raise _clone_failed(repo_url, first_exc, mirror) from first_exc


async def _sync_project_workspace(workspace: Path, repo_url: str, mirror: str = "") -> None:
    """把项目代码仓拉到工作区：空目录 clone，已有仓库 fetch + pull --ff-only。"""
    if workspace.exists() and any(workspace.iterdir()):
        if not is_git_repo(workspace):
            raise InvalidRequest(f"工作区已存在且不是 git 仓库：{workspace}")
        # fetch 走镜像；镜像不可用时回退直连，pull 复用同一条路径避免二次改写
        rewrite = _mirror_git_args(mirror) if _github_https_repo(repo_url) else []
        try:
            await _run_git(["-C", str(workspace), "fetch", "--all", "--prune"], config_args=rewrite)
        except _GitTimeout:
            raise
        except InvalidRequest as exc:
            if not rewrite:
                raise
            LOGGER.warning("镜像拉取失败，回退直连：%s", exc)
            rewrite = []
            await _run_git(["-C", str(workspace), "fetch", "--all", "--prune"])
        await _run_git(["-C", str(workspace), "pull", "--ff-only"], config_args=rewrite)
    else:
        workspace.parent.mkdir(parents=True, exist_ok=True)
        await _clone_repo(repo_url, workspace, mirror)
    if not is_git_repo(workspace):
        raise InvalidRequest(f"代码仓拉取后仍不是 git 仓库：{workspace}")


def is_git_repo(path: Path) -> bool:
    """目录是 git 仓库（含 worktree：.git 可以是目录或文件）。"""
    marker = path / ".git"
    return marker.exists() if path.is_dir() else False


def default_workspace(allowed_roots: list[str], default: str) -> str | None:
    """新建会话未指定工作区时的缺省值：必须在 allowed_roots 内且存在。"""
    candidate = default or (allowed_roots[0] if allowed_roots else "")
    if not candidate:
        return None
    try:
        return str(resolve_workspace(candidate, allowed_roots))
    except InvalidRequest:
        return None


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
        # None = 这一组里一条都没配价（界面显示「—」），不能写 0.0 冒充免费。
        "cost_usd": None,
        "unpriced_requests": 0,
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
                "cost_usd": None,
                "unpriced_requests": 0,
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
        if cost is None:
            bucket["unpriced_requests"] += 1
            totals["unpriced_requests"] += 1
            continue
        cost = float(cost)
        bucket["cost_usd"] = round((bucket["cost_usd"] or 0.0) + cost, 10)
        totals["cost_usd"] = round((totals["cost_usd"] or 0.0) + cost, 10)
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


def _approval_out(approval: ToolApproval) -> ApprovalOut:
    return ApprovalOut(
        call_id=approval.call_id,
        session_id=approval.session_id,
        request_id=approval.request_id,
        name=approval.name,
        arguments=approval.arguments,
        status=approval.status,
        decision=approval.decision,
        created_at=approval.created_at,
        decided_at=approval.decided_at,
    )


def _human_input_out(record: HumanInput) -> HumanInputOut:
    return HumanInputOut(
        input_id=record.input_id,
        call_id=record.call_id,
        session_id=record.session_id,
        request_id=record.request_id,
        name=record.name,
        question=record.question,
        options=list(record.options),
        status=record.status,
        answer=record.answer,
        created_at=record.created_at,
        decided_at=record.decided_at,
    )


def _tool_out(spec: ToolSpec) -> ToolOut:
    return ToolOut(
        name=spec.name,
        description=spec.description,
        parameters=spec.parameters,
        requires_approval=spec.requires_approval,
        provider=spec.provider,
    )


# ---------- 请求与响应模型 ----------


class SessionCreate(BaseModel):
    title: str | None = None
    model: str | None = None
    #: 会话工作区：必须是内核 `agent.allowed_roots` 之一的子目录，服务端校验后落库。
    workspace: str | None = None
    #: 绑定的仓库目录（ADE：每会话一个 worktree，M2 落地创建逻辑）。
    repo: str | None = None
    #: worktree 的基线引用（分支/标签/commit），缺省取仓库当前 HEAD。
    base_ref: str | None = None
    #: 归属项目；指定后工作区/仓库由项目决定。
    project_id: str | None = None
    #: 创建时绑定的图模型资产 id（设计 §8：会话创建时绑图，对话中禁止改绑）。
    graph_model_id: str | None = None
    #: 创建时直接绑定的工作令牌；项目继承仍按项目绑定实时解析。
    work_token_ids: list[str] = Field(default_factory=list)


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    workspace: str
    repo_url: str
    work_token_ids: list[str] = Field(default_factory=list)


class ProjectEnvRepair(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: 留空 = 清单里的全部步骤；指定则只建这一步。
    step: str = ""
    force: bool = True


class ProjectOut(BaseModel):
    id: str
    name: str
    workspace: str
    repo_url: str
    created_at: str
    updated_at: str
    session_count: int = 0
    #: 项目级沙箱覆盖（只含项目自己设的字段）；空字典 = 完全继承全局 `agent` 段。
    agent: dict[str, Any] = Field(default_factory=dict)


class ProjectsOut(BaseModel):
    items: list[ProjectOut]


class ProjectAgentIn(BaseModel):
    """项目沙箱覆盖的写入体。

    只接受 `bash_sandbox / sandbox_network / approval_mode / auto_approve /
    secret_masks`；空对象 = 清除覆盖、完全继承全局。放宽全局边界要部署方在
    `agent.allow_project_relax` 里显式开门，否则 400。
    """

    model_config = ConfigDict(extra="forbid")

    agent: dict[str, Any] = Field(default_factory=dict)


class ProjectAgentOut(BaseModel):
    project_id: str
    #: 项目自己设的覆盖（写什么读什么）。
    overrides: dict[str, Any] = Field(default_factory=dict)
    #: 全局 `agent` 段里这些字段的当前值（界面「继承」一栏显示它）。
    inherited: dict[str, Any] = Field(default_factory=dict)
    #: 最终生效值（= 覆盖优先，未设的取 inherited）。
    effective: dict[str, Any] = Field(default_factory=dict)
    #: 部署方是否允许项目放宽全局边界。
    allow_relax: bool = False
    #: 可覆盖字段白名单，界面据此渲染而不是硬编码。
    fields: list[str] = Field(default_factory=lambda: list(PROJECT_POLICY_FIELDS))


class ProjectSyncOut(BaseModel):
    project: ProjectOut
    head: str


class ProjectInstructionsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: 整份 AGENTS.md 原文；空字符串 = 清空（回退到 worktree 里提交的版本）。
    text: str


class ProjectInstructionsOut(BaseModel):
    project_id: str
    path: str
    exists: bool = False
    text: str = ""


class SessionPatch(BaseModel):
    title: str | None = None
    model: str | None = None


class RequestOverrides(BaseModel):
    """请求级配置与凭证：只在这一轮生效。

    不写回配置文件，也不改会话上记的别名——下一轮不带 overrides 就回到全局配置。
    凭证只接受 `${secret:NAME}` 引用，由服务端解析；明文一律拒绝：
    请求体会进日志、会话库与事件流，明文进去就等于泄露。
    """

    model_config = ConfigDict(extra="forbid")

    provider: str | None = None
    model: str | None = None
    base_url: str | None = None
    #: 厂商 → `${secret:NAME}`。
    credentials: dict[str, str] = Field(default_factory=dict)
    #: 请求级超时（秒）；不给就用适配器的默认值。
    timeout_s: float | None = None
    #: 透传给厂商的额外字段（进 `extra_body`）。
    vendor: dict[str, Any] = Field(default_factory=dict)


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
    #: 重新生成 / 编辑重发：先作废这一轮（必须是最后一轮），再按 items 写新消息。
    rewind_turn_id: str | None = None
    #: 回溯原因，只用于审计事件 `turn.rewound` 的 payload。
    rewind_reason: Literal["regenerate", "edit"] = "regenerate"
    #: 恢复挂起的工具调用：call_id → approve / deny / always。
    #: 非空时本请求跳过首轮模型调用，直接处理历史末尾没拿到结果的调用。
    tool_decisions: dict[str, str] = Field(default_factory=dict)
    #: 请求级配置与凭证（见 RequestOverrides）。
    overrides: RequestOverrides | None = None
    #: 前端构建号（`web/src/lib/version.ts` 的 APP_VERSION）与对话协议版本
    #: （`web/src/lib/protocol.ts` 的 CHAT_PROTOCOL）。只用于把「旧页面」认出来并
    #: 回一句能照做的提示，不参与鉴权与路由；缺省表示客户端没上报，按兼容处理。
    client_build: str | None = Field(default=None, max_length=64)
    client_protocol: int | None = Field(default=None, ge=0)


def _client_outdated(body: ChatRequest, reason: str) -> ClientOutdated:
    """旧页面被协议挡下：文案要能让用户照做（刷新页面），而不是让用户猜。"""
    LOGGER.info(
        "旧版客户端被拒：build=%s protocol=%s（服务端 %s / 协议 %s）",
        body.client_build,
        body.client_protocol,
        __version__,
        CHAT_PROTOCOL,
    )
    return ClientOutdated(
        f"{reason}。请强制刷新页面（桌面按 Cmd/Ctrl+Shift+R，手机下拉刷新）后重新发送；"
        "这条消息没有发出去，刷新后重发即可。",
        details={
            "client_build": body.client_build,
            "client_protocol": body.client_protocol,
            "server_version": __version__,
            "current_chat_protocol": CHAT_PROTOCOL,
            "min_chat_protocol": MIN_CHAT_PROTOCOL,
        },
    )


class ApprovalRequest(BaseModel):
    decision: ApprovalDecision


class ToolOut(BaseModel):
    name: str
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    requires_approval: bool = False
    provider: str = ""


class ToolListOut(BaseModel):
    items: list[ToolOut] = Field(default_factory=list)


class ApprovalOut(BaseModel):
    call_id: str
    session_id: str
    request_id: str = ""
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    status: str
    decision: str | None = None
    created_at: str = ""
    decided_at: str | None = None


class ApprovalListOut(BaseModel):
    items: list[ApprovalOut] = Field(default_factory=list)


class HumanInputOut(BaseModel):
    """一条待用户回答的问题（与审批分开：这里等的是答案，不是许可）。"""

    input_id: str
    call_id: str
    session_id: str
    request_id: str = ""
    name: str
    question: str
    options: list[str] = Field(default_factory=list)
    status: str
    answer: str | None = None
    created_at: str = ""
    decided_at: str | None = None


class HumanInputListOut(BaseModel):
    items: list[HumanInputOut] = Field(default_factory=list)


class HumanInputAnswerIn(BaseModel):
    answer: str = Field(min_length=1, description="用户的答案（选项文本或自由文本）")


class InboxPostRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    #: next_turn：排到下一轮（默认）；next_step：下一次 step 边界插进当前轮。
    target: Literal["next_turn", "next_step"] = "next_turn"
    #: 完整的规范条目（带附件引用时必须给，否则排队那一轮的图会丢）。
    items: list[Item] | None = None


class InboxItemOut(BaseModel):
    id: str
    session_id: str
    target: str
    text: str
    seq: int
    created_at: str
    #: 完整的规范条目（排队时带了附件才有；老行没有）。
    items: list[dict[str, Any]] | None = None
    #: queued：还在排队；claimed：已被某一轮领走、尚未落定（崩溃后可恢复）。
    state: str = "queued"
    claim_id: str | None = None


class InboxListOut(BaseModel):
    items: list[InboxItemOut] = Field(default_factory=list)


class StopRequest(BaseModel):
    session_id: str | None = None
    #: 谁点的停止：用于多端提示「已停止（来自 iPhone）」。
    requested_by: str | None = None
    #: 停止时要不要保留排队中的消息（DSH 的 keepInbox 语义）。
    #: 省略 = 丢弃（对齐 DSH：用户主动停止即丢弃排队输入，逐条记 discarded 事件）；
    #: true = 保留队列，等下一次用户动作再派发。
    keep_inbox: bool | None = None


class ResumeClaimRequest(BaseModel):
    """抢占一次挂起轮的恢复权（同一 call_id 只允许一台设备发 resume）。"""

    model_config = ConfigDict(extra="forbid")

    session_id: str
    call_id: str
    requested_by: str | None = None


class ResumeClaimOut(BaseModel):
    call_id: str
    turn_id: str
    claim_token: str


class AutoResumeItemOut(BaseModel):
    session_id: str
    title: str = ""
    status: str
    error: str | None = None
    error_code: str | None = None


class AutoResumeOut(BaseModel):
    previous_run: dict[str, Any] | None = None
    items: list[AutoResumeItemOut] = Field(default_factory=list)
    total: int = 0
    selection_limit: int = 10
    earlier_runs: list[dict[str, Any]] = Field(default_factory=list)


class AutoResumeDecideIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resume: list[str] = Field(default_factory=list)
    dismiss: list[str] = Field(default_factory=list)
    resume_all: bool = False
    dismiss_all: bool = False


class GoalActionRequest(BaseModel):
    """人工控制 goal：create / resume / pause / clear。"""

    model_config = ConfigDict(extra="forbid")

    action: Literal["create", "resume", "pause", "clear"]
    objective: str | None = None
    max_goal_rounds: int | None = None


class TodoOut(BaseModel):
    id: str
    content: str
    status: str
    parent_id: str | None = None
    weight: float = 1.0


class TodosOut(BaseModel):
    items: list[TodoOut] = Field(default_factory=list)


class GoalStateOut(BaseModel):
    """goal 的当前状态（/goal 与 /pulse 同形）。"""

    goal: dict[str, Any] | None = None
    armed: bool = False


class SessionPulseOut(BaseModel):
    """一次轮询拿齐前端需要的会话状态（减少请求数）。"""

    #: 与 `GET /sessions/{id}/status` 完全同形。
    status: dict[str, Any]
    approvals: list[ApprovalOut] = Field(default_factory=list)
    questions: list[HumanInputOut] = Field(default_factory=list)
    goal: GoalStateOut = Field(default_factory=GoalStateOut)
    todos: list[TodoOut] = Field(default_factory=list)
    inbox: list[InboxItemOut] = Field(default_factory=list)
    #: 上下文健康：poisoned / 连续退化轮数。只给横幅用，不参与模型请求。
    context_health: dict[str, Any] = Field(default_factory=dict)


class PendingApprovalOut(ApprovalOut):
    #: 会话标题：跨会话提示里要能看出「是哪条会话在等」。
    session_title: str = ""


class PendingHumanInputOut(HumanInputOut):
    session_title: str = ""


class PendingOut(BaseModel):
    """跨会话待处理项（审批与提问），只含仍存在的会话。"""

    approvals: list[PendingApprovalOut] = Field(default_factory=list)
    questions: list[PendingHumanInputOut] = Field(default_factory=list)


class VendorsUpdate(BaseModel):
    """整体替换厂商表。字段合法性由内核写入器校验。"""

    model_config = ConfigDict(extra="forbid")

    vendors: list[dict[str, Any]] = Field(default_factory=list)


class ModelsUpdate(BaseModel):
    """整体替换模型别名（与可选的 routing 段）。"""

    model_config = ConfigDict(extra="forbid")

    models: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    routing: dict[str, Any] | None = None
    #: 按型号配的上下文窗口（provider/model → tokens）；不给就不动这一节。
    context_windows: dict[str, Any] | None = None
    #: 按型号配的能力覆盖（provider/model → 能力字段）；不给就不动这一节。
    model_caps: dict[str, Any] | None = None


class SecretUpdate(BaseModel):
    """写入一个密钥。响应里只有名字，值永不回显。"""

    model_config = ConfigDict(extra="forbid")

    value: str


class SettingsWriteOut(BaseModel):
    """一次配置写入的结果：写了哪个文件、备份在哪、怎么生效的。"""

    write: dict[str, Any] = Field(default_factory=dict)
    applied: dict[str, Any] = Field(default_factory=dict)


class WebSettingsOut(BaseModel):
    """Web 搜索/抓取配置 + 生效判定（密钥只报「是否已配置」）。"""

    config: dict[str, Any]
    #: 按现在的配置与密钥，下一次 web_search 实际会用哪个后端。
    effective_provider: str
    #: 各后端密钥是否已配置（tavily / brave / serper）。
    key_configured: dict[str, bool] = Field(default_factory=dict)
    #: 密钥名（写进 data/secrets.yaml 的名字），给界面提示用。
    secret_names: dict[str, str] = Field(default_factory=dict)


class WebSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    web: dict[str, Any]


class SettingsRawOut(BaseModel):
    """配置文件原文（已脱敏）。`redacted` 是被盖掉的疑似密钥处数。"""

    path: str
    exists: bool = True
    text: str = ""
    redacted: int = 0


class SkillOut(BaseModel):
    name: str
    description: str = ""
    source: str = ""
    path: str = ""
    enabled: bool = True
    license: str = ""
    #: 只有上传到用户目录的技能能在界面上删除 / 覆盖。
    removable: bool = False


class SkillListOut(BaseModel):
    items: list[SkillOut] = Field(default_factory=list)
    #: 没装 skills 插件时为 false，界面据此给出提示。
    available: bool = True
    #: 上传落盘的目录（界面提示「放到哪了」）。
    upload_dir: str = ""


class SkillUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class SkillUpdateOut(BaseModel):
    name: str
    enabled: bool


class SkillInstallOut(BaseModel):
    """一次上传的结果：装了什么、替换了什么、落在哪个目录。"""

    installed: list[str] = Field(default_factory=list)
    replaced: list[str] = Field(default_factory=list)
    dir: str = ""


class McpToolOut(BaseModel):
    """一个 MCP server 声明的工具（注册表里的静态声明）。"""

    name: str
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    prompt: str = ""


class McpServerOut(BaseModel):
    """注册表里的一个 server。env 只给键名与占位符，值不回显。"""

    name: str
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str = ""
    timeout_ms: int = 30_000
    tools: list[McpToolOut] = Field(default_factory=list)
    tool_prompts: dict[str, str] = Field(default_factory=dict)


class McpListOut(BaseModel):
    items: list[McpServerOut] = Field(default_factory=list)
    #: 没装 mcp.runtime 插件时为 false。
    available: bool = True
    #: 注册表文件路径（界面提示「改的是哪个文件」）。
    registry_path: str = ""
    #: 注册表里的工具是否已进入工具表（插件未启用时为 false）。
    tool_count: int = 0


class McpServerIn(BaseModel):
    """新增 / 修改一个 server；env 值写 `***` 表示沿用已保存的值。"""

    model_config = ConfigDict(extra="forbid")

    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str = ""
    timeout_ms: int = 30_000
    tools: list[McpToolOut] = Field(default_factory=list)
    tool_prompts: dict[str, str] = Field(default_factory=dict)


class McpUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server: McpServerIn


class McpDiscoverOut(BaseModel):
    """`tools/list` 的结果：server 真正声明的工具。"""

    name: str
    tools: list[McpToolOut] = Field(default_factory=list)
    #: true = 已顺手写回注册表。
    saved: bool = False


class AgentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: dict[str, Any]


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str = Field(min_length=1, max_length=256)


class AuthOut(BaseModel):
    enabled: bool
    authenticated: bool


#: 简单登录限速：每 IP 每分钟最多 10 次失败。
_LOGIN_WINDOW_S = 60.0
_LOGIN_MAX_FAILURES = 10
_LOGIN_ATTEMPTS: dict[str, list[float]] = {}


def _login_guard(ip: str) -> None:
    now = time.monotonic()
    attempts = [item for item in _LOGIN_ATTEMPTS.get(ip, []) if now - item < _LOGIN_WINDOW_S]
    _LOGIN_ATTEMPTS[ip] = attempts
    if len(attempts) >= _LOGIN_MAX_FAILURES:
        raise RateLimited("登录尝试过多，请一分钟后再试")


def _login_failed(ip: str) -> None:
    _LOGIN_ATTEMPTS.setdefault(ip, []).append(time.monotonic())


def _login_succeeded(ip: str) -> None:
    _LOGIN_ATTEMPTS.pop(ip, None)


def reset_login_attempts() -> None:
    """测试用：清空限速状态。"""
    _LOGIN_ATTEMPTS.clear()


class AgentSettingsOut(BaseModel):
    """agent 段（沙箱与 worktree 边界）的视图；PUT 同形状写回。"""

    allowed_roots: list[str] = Field(default_factory=list)
    default_workspace: str = ""
    worktrees_root: str = ".ade/worktrees"
    #: 拉取 GitHub 仓库时走的中转（镜像）前缀；留空 = 直连 GitHub。
    git_mirror: str = ""
    #: 单轮输入 token 预算；0 = 不限制。超限暂停并把账单/进度讲清楚。
    #: 默认 22M 是线上 202 个 turn 的 p95，只拦极端长跑。
    max_turn_input_tokens: int = 22_000_000
    #: 单轮费用预算（币种由 meter 的 pricing.currency 决定）；0 = 不限制。
    max_turn_cost: float = 0.0
    #: 单轮模型轮次上限；0 = 不限制。到线走同一套预算暂停（reason=rounds）。
    max_turn_rounds: int = 0
    #: 掉线（页面挂起/断网、没有读者）后的输入 token 预算；0 = 不额外限制。
    detached_max_turn_input_tokens: int = 0
    #: 掉线后的费用预算；0 = 不额外限制。与全局预算取更严的那个。
    detached_max_turn_cost: float = 0.0
    #: 打转提醒：连续这么多轮既没取到新信息、也没改文件、也没写正文，就提醒一次；0 = 关闭。
    no_progress_nudge_rounds: int = 6
    #: 压缩抖动提醒：一轮内压缩达到这个次数就提醒一次（只提醒，不收口）；0 = 关闭。
    no_progress_compaction_rounds: int = 6
    #: 只读且没有可见输出连续这么多轮时提醒一次（不收口）；0 = 关闭。
    no_progress_silence_rounds: int = 20
    #: 进程重启后的续跑策略：off / ask / resume。
    auto_resume: Literal["off", "ask", "resume"] = "ask"
    #: 只自动续跑最近这么多秒内开始的中断轮；0 = 不按时间过滤。
    auto_resume_max_age_s: int = 86400
    #: 上一进程未 settle（疑似崩溃循环）时的策略。
    auto_resume_unsettled: Literal["off", "ask", "resume"] = "ask"
    #: 启动后多久算稳定运行。
    auto_resume_settle_ms: int = 60000
    #: 同时恢复多少个会话。
    auto_resume_concurrency: int = 2
    #: 恢复卡一次最多列多少项。
    auto_resume_selection_limit: int = 10
    command_timeout_s: int = 120
    max_output_chars: int = 20000
    #: `subagent` 工具的默认模型；空 = 跟随模型注册表的 routing.default。
    subagent_model: str = ""
    allow_bash_sandbox: bool = True
    bash_sandbox: Literal["auto", "bwrap", "none"] = "auto"
    #: 沙箱内 bash 是否允许出网；默认 true（对齐 DSH：沙箱只管文件效果）。
    sandbox_network: bool = True
    zgraph_tool_bin: str = ""
    skills_dirs: list[str] = Field(default_factory=list)
    graph_paths: list[str] = Field(default_factory=list)
    approval_mode: Literal["manual", "auto", "partition", "always"] = "manual"
    auto_approve: list[str] = Field(default_factory=list)
    #: 允许项目级覆盖把沙箱改得比全局更宽；默认 False（项目只能收紧）。
    allow_project_relax: bool = False
    #: 「本轮产出」卡片收的后缀（小写带点）；空 = 不按后缀过滤。
    deliverable_extensions: list[str] = Field(default_factory=list)


class PluginCounts(BaseModel):
    active: int = 0
    failed: int = 0


class HealthOut(BaseModel):
    status: str
    version: str
    plugins: PluginCounts
    #: 当前对话协议版本：排障时对一眼「页面 vs 网关」是不是同一代协议。
    chat_protocol: int = CHAT_PROTOCOL


class ModelsOut(BaseModel):
    aliases: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    routing: dict[str, Any] = Field(default_factory=dict)
    default: str | None = None
    #: `models.yaml` 顶层按型号配的上下文窗口（provider/model → tokens）。
    context_windows: dict[str, int] = Field(default_factory=dict)
    #: `models.yaml` 顶层按型号配的能力覆盖（provider/model → 能力字段）。
    model_caps: dict[str, dict[str, Any]] = Field(default_factory=dict)


class SessionOut(BaseModel):
    id: str
    title: str
    model: str | None = None
    created_at: str
    updated_at: str
    message_count: int = 0
    workspace: str | None = None
    repo: str | None = None
    branch: str | None = None
    base_ref: str | None = None
    worktree_status: str = "none"
    project_id: str | None = None
    #: 归档目录（系统按周自动创建）；为空 = 活跃会话。
    folder_id: str | None = None
    #: 归档时间（UTC ISO）；为空 = 活跃会话。用户重新对话时清空，会话回到活跃列表。
    archived_at: str | None = None


class WorkspaceChild(BaseModel):
    """allowed root 下的一级子目录，供新建会话时挑选。"""

    name: str
    path: str
    is_repo: bool = False


class WorkspaceRootOut(BaseModel):
    path: str
    name: str
    exists: bool = True
    children: list[WorkspaceChild] = Field(default_factory=list)


class WorkspacesOut(BaseModel):
    items: list[WorkspaceRootOut] = Field(default_factory=list)
    default: str | None = None


class WorktreeFileOut(BaseModel):
    path: str
    added: int = 0
    removed: int = 0


class WorktreeStatusOut(BaseModel):
    session_id: str
    branch: str
    base_ref: str
    worktree: str
    status: str
    dirty: bool = False
    commits_ahead: int = 0
    #: 合并目标（主仓库当前分支）。
    target: str = "main"
    files: list[WorktreeFileOut] = Field(default_factory=list)


class ReloadItemOut(BaseModel):
    id: str
    ok: bool = False
    error: str | None = None


class MergeOut(BaseModel):
    """一次本地合并的结果（发布工具用）。"""

    session_id: str
    target: str
    branch: str
    summary: str = ""
    reloaded: list[ReloadItemOut] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ShipRequest(BaseModel):
    """REST 一键发布选项：默认合并后推送 main 并打/推 tag。"""

    model_config = ConfigDict(extra="forbid")

    push: bool = True
    tag: bool = True


class ShipOut(BaseModel):
    merge: MergeOut
    pushed: bool = False
    push_output: str = ""
    tag: str | None = None
    #: 合并已成功但推送/tag 失败时的错误（此时 merge 仍然有效）。
    push_error: str | None = None


class FileEntryOut(BaseModel):
    name: str
    path: str
    type: str  # dir / file
    size: int | None = None


class FileListOut(BaseModel):
    path: str
    entries: list[FileEntryOut] = Field(default_factory=list)


class FileContentOut(BaseModel):
    path: str
    content: str
    size: int
    truncated: bool = False


class FileDiffOut(BaseModel):
    path: str
    base: str
    diff: str
    added: int = 0
    removed: int = 0
    untracked: bool = False
    truncated: bool = False


def _attachment_out(session_id: str, row: dict[str, Any]) -> AttachmentOut:
    """附件行 → 对外结构（带上浏览器可直接用的 url）。"""
    return AttachmentOut(
        **{key: row[key] for key in ("id", "session_id", "filename", "mime_type", "kind",
                                     "size", "sha256", "created_at")},
        url=f"{PREFIX}/sessions/{_url_quote(session_id)}/attachments/{_url_quote(row['id'])}",
    )


def _decode_filename(raw: str) -> str:
    """请求头里的文件名走 RFC 5987 的 filename* 或百分号编码；两种都认。"""
    value = (raw or "").strip()
    if not value:
        return ""
    if value.lower().startswith("utf-8''"):
        return _url_unquote(value[7:])
    return _url_unquote(value) if "%" in value else value


def _quote_filename(name: str) -> str:
    return _url_quote(name or "attachment")


class AttachmentOut(BaseModel):
    """一个已上传的附件（对齐 DSH 的 attachment）。"""

    id: str
    session_id: str
    filename: str
    mime_type: str
    #: image / text / file：决定请求里怎么展开（data URL / 内联正文 / file 分段）。
    kind: str
    size: int
    sha256: str = ""
    created_at: str = ""
    #: 浏览器可直接用的地址；图片才能内联显示，其它一律按下载处理。
    url: str = ""


class AttachmentListOut(BaseModel):
    items: list[AttachmentOut] = Field(default_factory=list)
    #: 限额（字节）：界面据此在选文件前就拦一次。
    max_bytes: int = 0
    max_inline_image_bytes: int = 0


class TurnUsageOut(BaseModel):
    turn_id: str
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    #: 最后一次上游调用的 prompt token = 这一刻真实的上下文占用。
    #: `input_tokens` 是全轮各次调用之和（账单口径），拿它算上下文百分比会算出
    #: 300% 这种假数字。算不出来（多轮但轨迹缺失）时为空，界面不显示百分比。
    context_input_tokens: int | None = None
    #: 没配价格时为空（界面显示「—」），不能当成免费。
    cost_usd: float | None = None
    #: 这一轮里没配价的调用数：>0 时费用只是部分之和，界面要标出来。
    unpriced_requests: int = 0
    steps: int = 0
    created_at: str = ""


class UsageTurnsOut(BaseModel):
    items: list[TurnUsageOut] = Field(default_factory=list)
    totals: dict[str, Any] = Field(default_factory=dict)


class SessionListOut(BaseModel):
    items: list[SessionOut] = Field(default_factory=list)
    next_cursor: str | None = None


class SessionFolderOut(BaseModel):
    """归档目录：**只有系统建**（每周日 23:00 北京时间自动归档）。

    没有对应的新建/改名/删除接口——目录是归档过程的产物，用户不能建。

    两级结构：`parent_id` 为空的是**周目录**（第一层，如 `2026 年第 10 周`），
    非空的是该周下的**项目目录**（第二层，会话挂在它上面）。
    """

    id: str
    #: 父目录：空 = 周目录（第一层）；否则是该周下的项目目录（第二层）。
    parent_id: str | None = None
    #: 归属项目；'' = 不属于任何项目的普通对话（子目录显示为「普通对话」）。
    scope: str = ""
    #: 周标识（`2026-W52`）：周目录全局唯一，项目目录在父目录内唯一。
    key: str
    #: 显示名：周目录是 `2026 年第 52 周`，项目目录是项目名 / `普通对话`。
    label: str
    kind: str = "archive"
    #: 这一周的开始（周一，北京时间日期 `YYYY-MM-DD`），用于排序；两层都有。
    period_start: str | None = None
    created_at: str
    session_count: int = 0


class SessionFoldersOut(BaseModel):
    items: list[SessionFolderOut] = Field(default_factory=list)


class MessageOut(BaseModel):
    id: str
    session_id: str
    parent_id: str | None = None
    role: str
    content: list[ContentPart] = Field(default_factory=list)
    usage: Usage | None = None
    status: str
    created_at: str
    #: 条目种类：message / function_call / function_call_output。
    item_type: str = "message"
    #: 工具条目的附加信息（call_id / name / arguments / vendor）。
    meta: dict[str, Any] = Field(default_factory=dict)
    #: 这一条属于哪一轮（与 session_events.turn_id 同源）。
    turn_id: str | None = None
    #: 会话内单调的条目序号：客户端拿它当增量拉取的游标。
    seq: int = 0


class TurnIndexItemOut(BaseModel):
    turn_id: str
    index: int
    first_seq: int
    last_seq: int
    message_count: int
    status: str = "completed"
    first_user_text: str = ""
    created_at: str


class TurnIndexOut(BaseModel):
    items: list[TurnIndexItemOut]


class TurnFileOut(BaseModel):
    """一轮里产出的文件（卡片数据）。"""

    path: str
    name: str = ""
    #: 最后一次产生该文件的工具：present 交付 / write、edit 写工具 / bash 命令落盘。
    source: Literal["write", "edit", "present", "bash"] = "write"
    presented: bool = False
    #: 写工具结果里带的增删行数；bash 与 present 没有，留 null。
    added: int | None = None
    removed: int | None = None


class TurnFilesItemOut(BaseModel):
    turn_id: str
    files: list[TurnFileOut] = Field(default_factory=list)


class TurnFilesOut(BaseModel):
    """整会话按轮汇总的产出文件（不分页）。"""

    items: list[TurnFilesItemOut] = Field(default_factory=list)
    #: 实际生效的后缀白名单（空 = 不按后缀过滤）。
    extensions: list[str] = Field(default_factory=list)


class MessageListOut(BaseModel):
    items: list[MessageOut] = Field(default_factory=list)
    next_cursor: str | None = None


class EventOut(BaseModel):
    """事件流里的一条记录。"""

    id: str
    session_id: str
    turn_id: str
    seq: int
    #: 会话级单调游标（迁移 010 之前落库的老行为 0）。
    stream_seq: int = 0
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
    #: 请求侧留痕是否逐字落库。默认关：每个模型回合只留引用（类型 / call_id / 字符数 /
    #: 摘要），header（工具集 + 系统块）只在变化时写全量。打开后新写入的行回到完整载荷，
    #: 用于需要逐字回放「模型当时看到的原文」的排查；历史行不会因此变回完整。
    request_trace_full: bool = False
    #: 附件限额（对齐 DSH 的 attachment）。上限按「单个文件」算，流式落盘时超了立刻中止。
    attachment_max_mb: int = 32
    #: 一次请求里内联图片的总预算：超出后旧图退化成占位文字（image-offload）。
    attachment_image_budget_mb: int = 20
    #: 文本附件内联进 prompt 的上限。
    attachment_text_kb: int = 200
    #: 一次请求里内联文本附件的**总量**上限：超出后旧附件退化成占位文字。
    #: 单文件上限管不住总量——20 份 60KB 的文档就是 1.2MB，一次就把上下文撑爆。
    attachment_text_total_kb: int = 512
    #: 非文本非图片附件（PDF 等）随请求上传的上限。
    attachment_file_mb: int = 8
    #: 每周自动归档：会话按「最后对话所在的周」进项目下的周目录，用户重新对话即移出。
    #: 默认开；关掉后目录/归档字段仍可读，只是不再有新目录产生。
    archive_enabled: bool = True
    #: 归档时刻（北京时间）：周日 23:00。写成配置项是为了能改（也便于测试）。
    archive_weekday: int = 6
    archive_hour: int = 23


class SessionRunner:
    """收件箱派发器：会话空闲时由网关自己开下一轮（对齐 DSH 的 host 侧 loop）。

    - 每个会话最多一个派发任务；
    - 一次只 claim 一条 next_turn，跑完再取下一条；
    - `pause()`（停止按钮）之后不再自动派发，直到用户再次触发（入队或直接发消息）。
    """

    #: 派发失败后的退避（秒）。次数用完就停，等下一次用户动作或启动扫描再试。
    #: 典型失败是 `WriterConflict`（上一进程残留的写者租约还没过期）：不重试的话
    #: 条目会一直躺在队列里，直到有人再发消息或某一轮结束才可能被领走。
    RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0, 15.0)

    def __init__(self, plugin: Plugin) -> None:
        self._plugin = plugin
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._paused: set[str] = set()

    def kick(self, session_id: str) -> None:
        """有活就派发；被暂停的会话不自动开跑。"""
        if not session_id or session_id in self._paused:
            return
        task = self._tasks.get(session_id)
        if task is not None and not task.done():
            return
        self._tasks[session_id] = asyncio.create_task(self._loop(session_id))

    def resume(self, session_id: str) -> None:
        self._paused.discard(session_id)

    def pause(self, session_id: str) -> None:
        self._paused.add(session_id)

    def busy(self, session_id: str) -> bool:
        task = self._tasks.get(session_id)
        return task is not None and not task.done()

    def paused(self, session_id: str) -> bool:
        """这个会话是否被停止按钮暂停了自动派发。"""
        return session_id in self._paused

    async def _loop(self, session_id: str) -> None:
        plugin = self._plugin
        failures = 0
        try:
            while True:
                running = plugin._running.get(session_id)
                holder = (running or {}).get("task")
                if holder is not None and not holder.done():
                    return  # 有前台轮在跑：等它结束前不再抢
                # 轮次边界领取：只领一条 next_turn（DSH 的「轮次边界一条排队提示词」）。
                # 领取只是追加事件、不删行，所以这里崩掉也不会丢消息。
                claim = plugin.inbox.claim(session_id, target="next_turn", limit=1)
                if claim is None:
                    return
                try:
                    await plugin._run_inbox_turn(session_id, claim)
                    failures = 0
                except asyncio.CancelledError:
                    plugin._release_inbox_claim(session_id, claim.claim_id, "cancelled")  # noqa: SLF001
                    raise
                except Exception as exc:  # noqa: BLE001 - 一轮失败不该卡住队列
                    LOGGER.warning("收件箱派发失败（%s）：%s", session_id, exc, exc_info=True)
                    # 幂等：_run_inbox_turn 已经放回过的话这里什么也不做。
                    plugin._release_inbox_claim(session_id, claim.claim_id, "dispatch_failed")  # noqa: SLF001
                    if plugin._stopping or self.paused(session_id):  # noqa: SLF001
                        return
                    if failures >= len(self.RETRY_DELAYS):
                        LOGGER.warning(
                            "收件箱派发连续失败（%s），暂停自动派发，等下一次用户动作",
                            session_id,
                        )
                        return
                    delay = self.RETRY_DELAYS[failures]
                    failures += 1
                    await asyncio.sleep(delay)
                    continue
        finally:
            self._tasks.pop(session_id, None)


class SessionHistoryService:
    """只读的会话历史能力：给 `recall` 工具把压缩句柄还原成原文。

    句柄（路径 + 行区间 + CRC + call_id）只是地址；正文一直在 `messages` 里。
    这里只暴露「按 call_id 取回原始工具结果」一个动作，不开放任意历史查询，
    避免工具层把整段会话读回上下文（那等于绕开压缩）。
    """

    def __init__(self, store: Any) -> None:
        self._store = store

    def tool_output(self, session_id: str, call_id: str) -> dict[str, Any] | None:
        if not session_id or not call_id:
            return None
        try:
            return self._store.tool_output(session_id, call_id)
        except Exception:  # noqa: BLE001 - 读历史失败不该打断工具调用
            LOGGER.warning("读取原始工具结果失败：%s/%s", session_id, call_id, exc_info=True)
            return None

    def range_items(
        self, session_id: str, from_seq: int, through_seq: int
    ) -> list[dict[str, Any]]:
        """按 messages.seq 区间取回原文（`recall(seq_range)` 的检索入口）。"""
        if not session_id or through_seq <= from_seq:
            return []
        try:
            return self._store.context_range_items(
                session_id, from_seq, through_seq, limit=200
            )
        except Exception:  # noqa: BLE001 - 读历史失败不该打断工具调用
            LOGGER.warning(
                "读取历史区间失败：%s/%s-%s", session_id, from_seq, through_seq, exc_info=True
            )
            return []


class ContextSurfaceService:
    """持久上下文视图能力：给 context.compaction 读/写 surface。

    只暴露 surface 的读与单事务提交；摘要生成、事实播种留在压缩插件里，
    存储层不反向依赖插件。
    """

    def __init__(self, store: Any) -> None:
        self._store = store

    def surface(self, session_id: str) -> dict[str, Any] | None:
        if not session_id:
            return None
        return self._store.context_surface(session_id)

    def commit(self, session_id: str, **kwargs: Any) -> dict[str, Any] | None:
        if not session_id:
            return None
        return self._store.commit_context_checkpoint(session_id, **kwargs)

    def observe(
        self,
        session_id: str,
        *,
        observed_tokens: int = 0,
        estimate_tokens: int | None = None,
        model: str | None = None,
        deployment: str | None = None,
    ) -> None:
        if not session_id:
            return
        self._store.record_context_observation(
            session_id,
            observed_tokens=observed_tokens,
            estimate_tokens=estimate_tokens,
            model=model,
            deployment=deployment,
        )

    def message_items(
        self, session_id: str, seqs: list[int], *, include_pairs: bool = False
    ) -> list[dict[str, Any]]:
        return self._store.context_message_items(
            session_id, seqs, include_pairs=include_pairs
        )

    def message_texts(self, session_id: str, seqs: list[int]) -> dict[int, str]:
        return self._store.context_message_texts(session_id, seqs)

    def range_items(
        self, session_id: str, from_seq: int, through_seq: int
    ) -> list[dict[str, Any]]:
        return self._store.context_range_items(session_id, from_seq, through_seq)

    def record_degradation(self, session_id: str, *, degraded: bool) -> dict[str, Any]:
        if not session_id:
            return {"degraded": False, "poisoned": False, "streak": 0}
        return self._store.record_context_degradation(session_id, degraded=degraded)

    def has_work_token(self, session_id: str) -> bool:
        return self._store.session_has_work_token(session_id)

    def recount_exists(
        self, session_id: str, *, material_from_seq: int, material_through_seq: int
    ) -> bool:
        return self._store.context_recount_exists(
            session_id,
            material_from_seq=material_from_seq,
            material_through_seq=material_through_seq,
        )


class SessionInboxService:
    """收件箱能力：管线在步骤边界来取「插话」（对齐 DSH 的 next-step 队列）。

    领取返回 `InboxClaim`（条目 + claim_id）：管线在下一步开始时落定它，
    轮次在下一步开始前结束就放回 next-turn 队首——领取不再等于「删掉」。
    """

    def __init__(self, plugin: Plugin) -> None:
        self._plugin = plugin

    def take_steering(self, session_id: str) -> InboxClaim | None:
        if not session_id or session_id in self._plugin._stop_discards:  # noqa: SLF001
            # 停止并丢弃队列期间不再领新的插话：领了也只会被落定，白白让这一轮收尾。
            return None
        try:
            claim = self._plugin.inbox.claim(session_id, target="next_step")
        except Exception:  # noqa: BLE001 - 取插话失败不该打断这一轮
            LOGGER.warning("读取收件箱插话失败：%s", session_id, exc_info=True)
            return None
        if claim is None or not claim.entries:
            return None
        items: list[Item] = []
        for entry in claim.entries:
            # 带附件的插话必须整条走 items，只取 text 会把图丢掉（判据 6）。
            for offset, raw in enumerate(entry.items or []):
                with contextlib.suppress(Exception):
                    item = Item(**raw)
                    # 注入的 user 消息带标识：落库时按它归账（判据 5），
                    # 一条入队条目拆出多条时补序号，避免撞成同一个消息 id。
                    item.id = item.id or (entry.id if offset == 0 else f"{entry.id}:{offset}")
                    items.append(item)
            if not entry.items:
                text = str(entry.text).strip()
                if text:
                    items.append(
                        Item(
                            type="message",
                            role="user",
                            content=[ContentPart(type="text", text=text)],
                            id=entry.id,
                        )
                    )
        if not items:
            # 一条都构造不出来：这次领取不能白拿，放回队首。
            self._plugin._release_inbox_claim(session_id, claim.claim_id, "empty_items")  # noqa: SLF001
            return None
        return InboxClaim(items=items, claim_id=claim.claim_id)

    def settle_steering(self, session_id: str, claim_id: str) -> None:
        with contextlib.suppress(Exception):
            self._plugin.inbox.settle(session_id, claim_id, reason="step_started")

    def release_steering(self, session_id: str, claim_id: str, reason: str = "turn_ended") -> None:
        with contextlib.suppress(Exception):
            self._plugin._release_inbox_claim(session_id, claim_id, reason)  # noqa: SLF001


class ReleaseToolProvider:
    """agent 侧发布工具：`git_merge` → `git_push_main` → `git_tag` 分步执行。"""

    plugin_id = PLUGIN_ID

    def __init__(self, plugin: Plugin) -> None:
        self._plugin = plugin

    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="git_merge",
                description=(
                    "Merge this session's branch into the project main branch with --no-ff. "
                    "Does not push or tag; the main checkout must be clean. Only use it when "
                    "the user explicitly asks to merge or publish."
                ),
                parameters={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                requires_approval=True,
                timeout_s=600.0,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="git_push_main",
                description=(
                    "Push the project main branch to origin. Only valid after git_merge; "
                    "does not merge or tag. Only use it when the user explicitly asks to publish."
                ),
                parameters={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                requires_approval=True,
                timeout_s=300.0,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="git_tag",
                description=(
                    "Create and push the next vX.Y.Z annotated tag on main HEAD. Only valid "
                    "after git_push_main, and it triggers the image build. Only use it when the "
                    "user explicitly asks to release."
                ),
                parameters={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                requires_approval=True,
                timeout_s=600.0,
                provider=PLUGIN_ID,
            ),
        ]

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        session_id = str((context or {}).get("session_id") or "")
        if not session_id:
            raise ValueError("发布工具需要 session_id")
        if name == "git_merge":
            merge = await self._plugin._git_merge(session_id)
            lines = [f"已合并到 {merge.target}（{merge.branch}）"]
            lines.extend(merge.warnings)
            return ToolResult(value="\n".join(lines), meta=merge.model_dump())
        if name == "git_push_main":
            pushed = await self._plugin._git_push_main(session_id)
            value = f"已推送 origin/{pushed['target']}"
            if pushed.get("output"):
                value += f"\n{pushed['output']}"
            return ToolResult(value=value, meta=pushed)
        if name == "git_tag":
            tagged = await self._plugin._git_tag(session_id)
            return ToolResult(
                value=f"已创建并推送 tag {tagged['tag']}（CI 会构建镜像）",
                meta=tagged,
            )
        raise KeyError(f"未知 api 工具：{name}")


class Plugin(PluginBase):
    """api.v1 插件：挂载 /api/v1 下的 REST 与 SSE 路由。"""

    config_model = Config

    def __init__(self) -> None:
        self._ctx: Any = None
        self._router: APIRouter | None = None
        self._store: SessionStore | None = None
        self._conn: sqlite3.Connection | None = None
        self._pending: dict[str, dict[str, Any]] = {}
        #: 压缩 start 的内存缓冲：end 说 skipped 就不落库，只留真正压过的那两次事件。
        self._compaction_starts: dict[str, tuple[str, dict[str, Any], str]] = {}
        #: 会话 → 最近一次写了全量 header 的那一行（摘要 + 位置）：header 只在变化时写全量。
        self._trace_headers: dict[str, dict[str, Any]] = {}
        #: 已经从库里播种过 header 缓存的会话：避免每个回合都去读最近一行。
        self._trace_seeded: set[str] = set()
        #: 会话 → 正在跑的请求（request_id 与承载它的 asyncio.Task），供 /chat/stop 用。
        self._running: dict[str, dict[str, Any]] = {}
        #: 生成轮 → 运行态（读者集合）。断连后仍留在这里，供 resume/status 查。
        self._streams: dict[str, _TurnStream] = {}
        #: request_id → 运行态；管线预算门用它判断「这一轮还有没有读者」。
        self._runs_by_request: dict[str, _TurnStream] = {}
        #: 收件箱派发器：会话空闲时由网关自己开下一轮。
        self._runner = SessionRunner(self)
        #: 重启恢复：marker + settle + 恢复卡。
        self._auto_resume = AutoResumeService(self)
        #: 每周自动归档（周日 23:00 北京时间）：会话按最后对话所在周进项目下的周目录。
        self._archive: SessionArchiveService | None = None
        #: 人工 /chat/stop 的 request_id：turn.end 时据此删掉 marker。
        self._user_stops: set[str] = set()
        #: 会话 → 已经因为「只回计划就收尾」自动续过几次：防止空转烧钱。
        self._dangling_continues: dict[str, int] = {}
        #: 会话 → 已经因为「格式类失败」自动续过几次：失败轮不该让会话静默死掉。
        self._failure_continues: dict[str, int] = {}
        self._stopping = False
        #: 会话同步流的等待器：写入后 set 全部，订阅者自己从库里读增量。
        #: 用 Event 而不是 per-client 队列——慢客户端只会变慢，不会丢帧。
        self._waiters: dict[str, set[asyncio.Event]] = {}
        #: resume 抢占：call_id → 抢到的设备标识（内存即可，进程重启后挂起轮本就要重新审批）。
        self._resume_claims: dict[str, str] = {}
        #: 附件表与磁盘（setup 里按 storage.files 建）。
        self._attachments: AttachmentStore | None = None
        #: 收件箱（事件 + 投影；setup 里建）。
        self._inbox: SessionInbox | None = None
        #: 用户刚点了「停止并丢弃队列」的会话：这一轮收尾时的放回改成落定
        #: （对齐 DSH「清空队列的取消会落定领取」），意图随承载轮次的任务结束而清掉。
        self._stop_discards: set[str] = set()
        #: 会话 → 当前挂起中的轮次 id：审批事件按它归档（判据 9）。
        #: 挂起期间 turn 保持打开，所以这个映射比 `_running` 活得久。
        self._approval_turn: dict[str, str] = {}
        #: 会话 → 还没落定的模型选择（`model/selection` 的 pending 侧）。回包后清。
        self._model_pending: dict[str, dict[str, Any]] = {}
        #: 已落日志的审批事件 `(call_id, type, status)`：同步钩子与事件总线
        #: 双通道都会调 `_on_approval_event`，靠它做幂等（判据 9 的配对不能重复）。
        self._approval_logged: set[tuple[str, str, str]] = set()

    # ---------- 生命周期 ----------

    async def setup(self, ctx: Any) -> None:
        self._ctx = ctx
        self._stopping = False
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
        # 收件箱：事件 + 投影（对齐 DSH 的 agent/inbox/*）。旧表存量行在这里转成事件。
        self._inbox = SessionInbox(self._store)
        with contextlib.suppress(Exception):
            migrated = self._inbox.migrate_legacy_table()
            if migrated:
                LOGGER.info("收件箱旧表存量行已转成事件：%s 条", migrated)
        # 进程重启：领取它们的轮次已经不存在了，已领取未落定的条目放回 next-turn 队首。
        self._recover_inbox_claims()
        # 派生投影（阶段 5）：`messages` 由会话日志重建。旧库升级上来时既没有
        # 日志也没有版本戳，这里把存量 messages 行补成日志事件再重建——
        # 派生器版本不符时同样走这条路径（判据 12）。启动期出错只记日志：
        # 不能因为一个坏会话让整个网关起不来。
        try:
            self._bootstrap_derived()
        except Exception:  # noqa: BLE001 - 启动期兜底，但不能静默
            LOGGER.exception("启动期派生投影对齐失败")
        # 附件：库里只存元数据，字节落在 storage.files 下（不进 content_json）。
        self._attachments = AttachmentStore(conn, ctx.storage.files_dir())
        # 所有写入路径（事件、消息）都从这里广播，不需要逐个改调用点。
        self._store.on_append = self._notify_session
        agent_cfg = getattr(ctx.runtime.config, "agent", None)
        self._worktrees = WorktreeService(
            worktrees_root=getattr(agent_cfg, "worktrees_root", ".ade/worktrees")
            or ".ade/worktrees"
        )

        ctx.capabilities.provide("endpoint", self)
        # 项目级沙箱覆盖的解析服务：tool.runtime / tools.code / tools.jobs 按会话问它。
        # 现读全局 agent 段（设置页改完立即生效），不缓存解析结果。
        ctx.capabilities.provide(
            PROJECT_POLICY_CAPABILITY,
            ProjectPolicyService(
                self._store,
                agent_config=lambda: getattr(
                    getattr(getattr(ctx, "runtime", None), "config", None), "agent", None
                ),
            ),
            priority=10,
        )
        # 项目共享环境区（docs/shared-env.md）：tools.code/jobs、plugins.env 按会话问它。
        self._project_env = ProjectEnvCapability(
            self._store,
            agent_config=lambda: getattr(
                getattr(getattr(ctx, "runtime", None), "config", None), "agent", None
            ),
        )
        ctx.capabilities.provide(PROJECT_ENV_CAPABILITY, self._project_env, priority=10)
        # 收件箱：正在生成时排队的消息 + step 边界的插话
        ctx.capabilities.provide("session_inbox", SessionInboxService(self), priority=50)
        # 压缩句柄的还原入口：tools.recall 按 call_id 取回原始工具结果
        ctx.capabilities.provide(
            "session_history", SessionHistoryService(self._store), priority=50
        )
        # 持久上下文视图：压缩插件落 checkpoint，请求装配按 material_through 取增量
        ctx.capabilities.provide(
            "context_surface", ContextSurfaceService(self._store), priority=50
        )
        # 单轮预算：掉线后自动收紧（0 = 用户不额外限制）
        ctx.capabilities.provide("turn_budget", DetachedBudget(self), priority=50)
        # agent 侧发布工具（需要人工审批）：让自开发流程能自己走到 push + tag。
        ctx.capabilities.provide("tool_provider", ReleaseToolProvider(self), priority=60)
        ctx.events.subscribe("llm.completed", self._on_llm_completed)
        # 请求侧留痕：管线在 on_llm_pre 之后、真正发给模型之前发布的
        ctx.events.subscribe("request.bound", self._on_request_bound)
        # 轨迹：turn/step/tool 事件先在内存里排队，轮末按序落库（见 _record_events）
        for event_name in TURN_EVENT_TYPES:
            ctx.events.subscribe(event_name, self._on_turn_event)
        ctx.events.subscribe("turn.progress", self._on_turn_progress)
        # 「只回计划就收尾」：管线在放弃催促时发一条，用来给最后一条正文打标记，
        # 让界面能提示「这一轮像是没说完」。
        ctx.events.subscribe("turn.suspicious", self._on_turn_suspicious)
        # 审批审计（判据 9）：asked / decided 成对写进会话日志。
        # 注册成**同步**钩子：审批状态必须在运行时返回前就落库，否则「挂起已建立、
        # 日志里还没有 asked」这个窗口会让配对检查漏判。
        runtime_obj = getattr(ctx, "runtime", None)
        if runtime_obj is not None:
            runtime_obj.approval_audit = self._on_approval_event
        # 事件总线也订阅一份：运行时若在别的进程/未接钩子，仍能从总线补记。
        ctx.events.subscribe("tool.approval_asked", self._on_approval_event)
        ctx.events.subscribe("approval.decided", self._on_approval_event)
        # 提问通道同样成对落日志（question/asked 与 question/decided）。
        ctx.events.subscribe("tool.human_input_asked", self._on_approval_event)
        ctx.events.subscribe("human_input.decided", self._on_approval_event)
        # 压缩留痕：被裁掉的内容模型这一轮没看到，但要能查到
        ctx.events.subscribe("context.compacted", self._on_context_compacted)
        # 退化正文：正文被折叠入库后原文只剩内核事件，落一条状态事件供复盘。
        ctx.events.subscribe("turn.filler", self._on_turn_filler)
        # 压缩事务：start 没有配对的 end，就说明进程崩/被取消在压缩中间。
        ctx.events.subscribe("context.compaction.start", self._on_context_compaction_phase)
        ctx.events.subscribe("context.compaction.end", self._on_context_compaction_phase)
        # 落库诊断：没压成（skipped）与全量重压（full_recompress）以前完全看不见，
        # 复盘只能靠猜「为什么每轮起手都要压一遍」。两条都落状态事件。
        ctx.events.subscribe(
            "context.compaction.skipped", self._on_context_compaction_note
        )
        ctx.events.subscribe(
            "context.compaction.full_recompress", self._on_context_compaction_note
        )
        # 进程重启对账：有 turn.context 没有 turn.end 的轮次补 interrupted
        self._reconcile_interrupted()
        # 重启恢复：marker 扫描 + 恢复卡/自动续跑
        await self._auto_resume.startup()
        # 每周自动归档：周日 23:00（北京时间）；停机期间漏掉的那次启动时补跑。
        self._archive = SessionArchiveService(
            self,
            weekday=int(getattr(ctx.config, "archive_weekday", 6)),
            hour=int(getattr(ctx.config, "archive_hour", 23)),
            enabled=bool(getattr(ctx.config, "archive_enabled", True)),
        )
        await self._archive.startup()
        # setup 全部完成后再派发：库里已经排队的收件箱条目（SIGKILL 后不会自己动）。
        self._kick_queued_inboxes()

    async def teardown(self) -> None:
        self._stopping = True
        if self._archive is not None:
            await self._archive.stop()
            self._archive = None
        await self._auto_resume.stop()
        # 先收口再取消：任务一取消，生成就再也不会自己写 turn.end（线上 2026-12-24
        # 的会话就是这样留下一轮永远「还在跑」的生成，重启对账也没兜住）。
        self._close_running_turns(reason="service_shutdown")
        tasks = [
            entry["task"]
            for entry in list(self._running.values())
            if entry.get("task") is not None and not entry["task"].done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            with contextlib.suppress(BaseException):
                await asyncio.gather(*tasks, return_exceptions=True)
        self._running.clear()
        self._streams.clear()
        self._runs_by_request.clear()
        self._user_stops.clear()
        self._dangling_continues.clear()
        self._failure_continues.clear()
        self._pending.clear()
        self._compaction_starts.clear()
        self._resume_claims.clear()
        for events in self._waiters.values():
            for waiter in events:
                waiter.set()
        self._waiters.clear()
        if self._store is not None:
            self._store.on_append = None
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None
        self._store = None
        self._project_env: ProjectEnvCapability | None = None
        self._env_tasks: set[asyncio.Task[Any]] = set()
        self._router = None

    def _close_running_turns(self, *, reason: str) -> None:
        """停机前把还在跑的轮次在库里收口，并释放会话写租约。

        `_running` 里的任务此刻还活着，写租约也在内存里（`log.current_owner` 非空），
        所以 `add_message` 能正常落库；如果没有活跃租约就先取一把再写。
        """
        if self._store is None:
            return
        for session_id, entry in list(self._running.items()):
            run = entry.get("run")
            turn_id = str(getattr(run, "generation_id", "") or "")
            if not turn_id:
                request_id = str(entry.get("request_id") or "")
                turn_id = f"{session_id}:{request_id}" if request_id else ""
            if not turn_id:
                continue
            try:
                if self._store.log.current_owner is None:
                    with self._store.log.lease(session_id):
                        self._close_open_turn(session_id, turn_id, reason=reason)
                else:
                    self._close_open_turn(session_id, turn_id, reason=reason)
            except Exception as exc:  # noqa: BLE001 - 单个会话失败不能挡住停机
                LOGGER.warning("停机收口失败 %s/%s：%s", session_id, turn_id, exc)
            finally:
                with contextlib.suppress(Exception):
                    self._store.log.force_release(session_id)

    def _reconcile_interrupted(self) -> None:
        """启动对账：进程重启丢掉的内存轮次，在库里补成 `interrupted`。

        崩溃时 `_record_events` 的 finally 没跑，轨迹事件（含 turn.end）整批丢失；
        但 turn.context、增量事件与工具结果事件是逐条落库的。除了补 turn.end，
        还要把悬空的工具调用收口成真实结果或明确的 error 结果——否则下一次
        请求会带着「有 tool call 没结果」的历史，厂商直接 400。
        """
        try:
            rows = self.store.unfinished_turns(limit=200)
        except Exception as exc:  # noqa: BLE001 - 对账失败不能挡住服务启动
            LOGGER.warning("启动对账查询失败：%s", exc)
            return
        for row in rows:
            session_id = str(row["session_id"])
            turn_id = str(row["turn_id"])
            if self.store.get_session(session_id) is None:
                continue
            try:
                # 上一进程若被 SIGKILL（自部署重启打满 systemd TimeoutStopSec 就会），
                # 正常停机的 force_release 没机会跑，session_writers 会留一行到
                # 30 分钟租约过期。不先释放，下面收口自己的写入也会被 WriterConflict
                # 拒绝，会话就一直带着「上一轮还在跑」的假状态。
                self.store.log.force_release(session_id)
                self._close_open_turn(session_id, turn_id, reason="startup_reconcile")
            except Exception as exc:  # noqa: BLE001 - 单轮失败不影响其他轮
                LOGGER.warning("启动对账写入失败 %s/%s：%s", session_id, turn_id, exc)

    def _close_open_turn(self, session_id: str, turn_id: str, *, reason: str) -> None:
        """把一轮没有正常收尾的生成补成 `interrupted`。

        悬空的工具调用先回填结果（有 tool_result 就用真实结果、开始过但没结果用
        `ABORTED`、没开始用 `ABORTED_BEFORE_DISPATCH`），再补一条助手说明，最后
        写 `step.end` 与 `turn.end`（`synthesized=true`，并带上收口原因）。

        两处调用：启动对账（上一进程崩溃/被杀）与**关机**（本进程要停了）。关机
        不能等下次启动——那期间会话会一直显示「还在跑」，恢复卡也指向一轮永远
        没有结论的生成。
        """
        request_id = turn_id.rsplit(":", 1)[-1]
        events = self.store.turn_events(session_id=session_id, turn_id=turn_id)
        if any(event["type"] == "turn.end" for event in events):
            # 已经收口过（关机收口后 fixture 再 teardown 一次、或对账重跑）：幂等返回。
            return
        items = [Item(**entry) for entry in self.store.turn_items(session_id, turn_id)]
        dangling = pending_calls(items)
        result_events = {
            str(event["payload"].get("call_id")): event
            for event in events
            if event["type"] == "tool_result" and event["payload"].get("call_id")
        }
        started = {
            str(event["payload"].get("call_id"))
            for event in events
            if event["type"] in ("tool.start", "tool_result")
            and event["payload"].get("call_id")
        }
        next_seq = self.store.turn_max_seq(session_id, turn_id) + 1
        for call in dangling:
            known = result_events.get(call.call_id)
            if known is not None:
                # 工具其实已经跑完，只是助手消息没来得及落库：用真实结果补齐。
                output = str(known["payload"].get("output") or "")
                status = str(known["payload"].get("status") or "ok")
                meta = dict(known["payload"].get("meta") or {})
                meta["synthesized"] = True
                meta["reason"] = reason
                vendor: dict[str, Any] = {"status": status, "meta": meta}
                known_error = known["payload"].get("error")
                if isinstance(known_error, dict):
                    vendor["error"] = known_error
            elif call.call_id in started:
                output = (
                    "工具已经开始执行，但服务进程中断，结果未知。"
                    "请先检查工作区，再决定是否重试。"
                )
                status = "error"
                meta = {"synthesized": True, "reason": "tool_outcome_unknown"}
                # 结构化错误：已开始执行、结果未知（判据 11）。
                # 以前这里没有 vendor，界面按 `vendor.status ?? 'ok'` 会把
                # 这类条目显示成「已完成」。
                vendor = {
                    "status": status,
                    "meta": meta,
                    "error": {"name": call.name, "code": "ABORTED", "reason": output},
                }
            else:
                output = "工具还没有开始执行，服务进程就中断了。需要的话请重新调用。"
                status = "error"
                meta = {"synthesized": True, "reason": "tool_not_started"}
                vendor = {
                    "status": status,
                    "meta": meta,
                    "error": {
                        "name": call.name,
                        "code": "ABORTED_BEFORE_DISPATCH",
                        "reason": output,
                    },
                }
            extra = Item(
                type="function_call_output",
                call_id=call.call_id,
                name=call.name,
                content=[ContentPart(type="text", text=output)],
            )
            self.store.add_item(
                session_id=session_id,
                item_type="function_call_output",
                role="tool",
                content=[part.model_dump() for part in extra.content],
                meta={
                    "call_id": call.call_id,
                    "name": call.name,
                    "arguments": call.arguments,
                    "vendor": vendor,
                    **meta,
                },
                parent_id=self.store.last_message_id(session_id),
                status="interrupted",
                turn_id=turn_id,
            )
            if known is None:
                self.store.append_event(
                    session_id=session_id,
                    turn_id=turn_id,
                    seq=next_seq,
                    type="tool_result",
                    payload={
                        "type": "tool_result",
                        "seq": next_seq,
                        "request_id": request_id,
                        "call_id": call.call_id,
                        "name": call.name,
                        "output": output,
                        "status": status,
                        "meta": meta,
                        "error": vendor.get("error"),
                    },
                )
                next_seq += 1
        if not self.store.turn_has_assistant(session_id, turn_id):
            self.store.add_message(
                session_id=session_id,
                role="assistant",
                content=[{"type": "text", "text": INTERRUPTED_NOTICE}],
                parent_id=self.store.last_message_id(session_id),
                status="interrupted",
                turn_id=turn_id,
            )
        self.store.append_event(
            session_id=session_id,
            turn_id=turn_id,
            seq=next_seq,
            type="step.end",
            payload={
                "session_id": session_id,
                "turn_id": turn_id,
                "status": "interrupted",
                "synthesized": True,
                "reason": reason,
            },
        )
        next_seq += 1
        self.store.append_event(
            session_id=session_id,
            turn_id=turn_id,
            seq=next_seq,
            type="turn.end",
            payload={
                "session_id": session_id,
                "turn_id": turn_id,
                "status": "interrupted",
                "synthesized": True,
                "reason": reason,
            },
        )
        LOGGER.info("轮次收口：%s/%s（%s）", session_id, turn_id, reason)

    def routes(self) -> list[tuple[str, Any]]:
        """endpoint 能力的接口：返回 [(prefix, router)]。"""
        return [(PREFIX, self._router)] if self._router is not None else []

    # ---------- 内部工具 ----------

    @property
    def store(self) -> SessionStore:
        if self._store is None:
            raise GatewayError("会话存储尚未初始化", code="not_ready", status=503)
        return self._store

    @property
    def inbox(self) -> SessionInbox:
        if self._inbox is None:
            raise GatewayError("收件箱尚未初始化", code="not_ready", status=503)
        return self._inbox

    def _release_inbox_claim(self, session_id: str, claim_id: str, reason: str) -> None:
        """放回一次领取；用户刚点了「停止并丢弃队列」时改成落定。

        停止时队列已经被丢弃了，这一轮收尾再把在飞的领取放回队首，等于把用户
        明确不要的输入又塞回队列（DSH：清空队列的取消会落定领取）。
        """
        if session_id in self._stop_discards:
            self.inbox.settle(session_id, claim_id, reason=f"stop_discarded:{reason}")
            return
        self.inbox.release(session_id, claim_id, reason=reason)

    @contextlib.contextmanager
    def _writer_lease(self, session_id: str) -> Iterator[str]:
        """在一轮生成期间持有会话写租约（判据 13：每会话单写者）。

        `ConcurrencyGate` 只保证「同一会话只允许一个生成」这一进程内语义；
        写租约是**库级**的——即使将来多进程部署，第二个写者也会被拒绝而不是
        静默乱序。租约随 with 块释放，进程崩溃则由过期时间接管。
        """
        with self.store.log.lease(session_id) as owner:
            yield owner

    def _bootstrap_derived(self) -> None:
        """启动期把派生投影对齐到会话日志（阶段 5 的升级路径）。

        三种情况：
        * 新库：没有会话，什么也不做；
        * 老库升级上来：`messages` 有行但没有日志——把存量行补成日志事件
          （与 `scripts/migrate-session-log.py forward` 同一套规则），再重建；
        * 派生器版本变了：版本戳不符，直接重建（判据 12）。
        """
        if self._store is None:
            return
        store = self._store
        sessions = [
            row["id"] for row in store._conn.execute("SELECT id FROM sessions").fetchall()
        ]
        if not sessions:
            return
        backfilled = 0
        for session_id in sessions:
            # 有派生消息但没日志 = 老库升级（或日志被清空过）：先补日志。
            has_log = store._conn.execute(
                "SELECT 1 FROM session_log_events WHERE session_id = ? LIMIT 1", (session_id,)
            ).fetchone()
            has_messages = store._conn.execute(
                "SELECT 1 FROM messages WHERE session_id = ? LIMIT 1", (session_id,)
            ).fetchone()
            if has_messages and not has_log:
                backfilled += self._backfill_log_from_messages(session_id)
            if store.log.needs_rebuild(session_id):
                store.rebuild_messages(session_id)
        if backfilled:
            LOGGER.info("会话日志回填：%s 条存量消息已转成日志事件", backfilled)

    def _backfill_log_from_messages(self, session_id: str) -> int:
        """把某会话存量 `messages` 行补成日志事件；返回条数。

        规则与 `scripts/migrate-session-log.py` 的 `_row_payload` 保持一致，
        保证「先升级再用脚本迁移」与「脚本先迁移」得到同样的日志。
        """
        store = self._store
        if store is None:
            return 0
        rows = store._conn.execute(
            "SELECT id, session_id, parent_id, role, content_json, usage_json, status,"
            " created_at, item_type, meta_json, seq, turn_id FROM messages"
            " WHERE session_id = ? ORDER BY seq ASC, id ASC",
            (session_id,),
        ).fetchall()
        moved = 0
        with store._conn:
            for row in rows:
                item_type = row["item_type"] or "message"
                role = row["role"]
                meta = json.loads(row["meta_json"] or "{}")
                if item_type == "function_call":
                    etype = "tool/call"
                elif item_type == "function_call_output":
                    etype = "tool/result"
                elif role == "user":
                    etype = "user/message"
                elif role == "system":
                    etype = "system/message"
                else:
                    etype = "assistant/message"
                payload: dict[str, Any] = {
                    "item_id": row["id"],
                    "role": role,
                    "content": json.loads(row["content_json"] or "[]"),
                    "meta": meta,
                    "parent_id": row["parent_id"],
                    "usage": json.loads(row["usage_json"]) if row["usage_json"] else None,
                    "status": row["status"],
                    "created_at": row["created_at"],
                    "message_seq": int(row["seq"]) if row["seq"] is not None else 0,
                }
                if item_type in ("function_call", "function_call_output"):
                    payload["call_id"] = meta.get("call_id")
                    payload["name"] = meta.get("name")
                    payload["arguments"] = meta.get("arguments")
                    if item_type == "function_call_output":
                        if meta.get("vendor") is not None:
                            payload["vendor"] = meta["vendor"]
                        content = json.loads(row["content_json"] or "[]")
                        if len(content) == 1 and content[0].get("type") == "text":
                            payload["output"] = content[0].get("text", "")
                store._conn.execute(
                    "INSERT INTO session_log_events"
                    " (id, session_id, log_seq, turn_id, type, payload_json, rpc_id, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
                    (
                        f"log_backfill_{row['id']}",
                        session_id,
                        store.log.next_seq(session_id),
                        row["turn_id"] or STATE_TURN,
                        etype,
                        json.dumps(payload, ensure_ascii=False, default=str),
                        row["created_at"],
                    ),
                )
                moved += 1
        return moved

    def _recover_inbox_claims(self) -> None:
        """进程重启：把「已领取未落定」的收件箱条目放回 next-turn 队首。

        领取它们的轮次只存在于内存里，进程没了就再没有人会落定或放回它们。
        启动期出错只记日志（不能因为一条坏历史让整个网关起不来），条目会留在
        `claimed` 状态，`GET /inbox` 仍能看到。
        """
        if self._inbox is None or self._store is None:
            return
        try:
            with self._store.connection() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT session_id FROM inbox_projection WHERE state = 'claimed'"
                ).fetchall()
            for row in rows:
                released = self._inbox.recover_claimed(str(row["session_id"]))
                if released:
                    LOGGER.info("收件箱重启恢复：%s 放回 %s 条", row["session_id"], released)
        except Exception as exc:  # noqa: BLE001 - 启动期不能因坏历史整体失败
            LOGGER.warning("收件箱重启恢复失败：%s", exc, exc_info=True)

    def _kick_queued_inboxes(self) -> None:
        """启动时把还有排队条目的会话重新交给 runner。

        排队条目只会在「入队」或「某一轮结束」时被 kick。进程被 SIGKILL 后，
        库里已经排队、但还没派发的条目不会自己动；启动时补一次 kick，否则要等
        用户下一次发消息才会被领走。
        """
        if self._inbox is None or self._store is None:
            return
        try:
            sessions = self._inbox.queued_sessions()
        except Exception as exc:  # noqa: BLE001 - 启动期不能因坏历史整体失败
            LOGGER.warning("启动时读取收件箱队列失败：%s", exc, exc_info=True)
            return
        for session_id in sessions:
            if self._store.get_session(session_id) is None:
                continue
            self._runner.kick(session_id)

    @property
    def attachments(self) -> AttachmentStore:
        if self._attachments is None:
            raise GatewayError("附件存储尚未初始化", code="not_ready", status=503)
        return self._attachments

    def _attachment_limits(self) -> Limits:
        """配置里的 MB/KB 数字 → 字节限额（界面上的说明也走这一份）。"""
        cfg: Config = self._ctx.config
        return Limits(
            max_bytes=max(1, cfg.attachment_max_mb) * 1024 * 1024,
            max_inline_image_bytes=max(1, cfg.attachment_image_budget_mb) * 1024 * 1024,
            inline_text_bytes=max(1, cfg.attachment_text_kb) * 1024,
            max_inline_text_bytes_total=max(1, cfg.attachment_text_total_kb) * 1024,
            max_inline_file_bytes=max(1, cfg.attachment_file_mb) * 1024 * 1024,
        )

    def _default_model(self) -> str | None:
        routing = self._ctx.runtime.registry.routing()
        return routing.default

    def _check_reasoning_effort(self, model: str, effort: str | None) -> None:
        """请求级档位预检：进流之前就报 400。

        不预检的话这个错会变成流里的 error 事件——HTTP 已经是 200 了，
        用户只能从「生成失败」里猜原因。
        """
        value = (effort or "").strip()
        if not value:
            return
        candidates = self._ctx.runtime.registry.resolve(model)
        if not candidates:
            return  # 路由阶段会报「没有满足要求的模型部署」
        reasons: list[str] = []
        for deployment in candidates:
            reason = effort_error(capability_from_caps(deployment.caps), value)
            if reason is None:
                return
            reasons.append(f"{deployment.key}：{reason}")
        raise InvalidRequest(
            f"模型 {model} 不支持思考档位「{value}」——" + "；".join(reasons)
        )

    @property
    def worktrees(self) -> WorktreeService:
        """每次按当前 agent 配置构造：设置页改了 worktrees_root 不需要重载本插件。"""
        agent_cfg = getattr(self._ctx.runtime.config, "agent", None)
        return WorktreeService(
            worktrees_root=getattr(agent_cfg, "worktrees_root", ".ade/worktrees") or ".ade/worktrees"
        )

    def _instruction_root(self, session: dict[str, Any]) -> str | None:
        """项目根 AGENTS.md 的目录：有 project 时以它为准（面板编辑的就是这份）。

        没挂 project 但绑定了仓库的会话（直接按 repo 建 worktree）回退到仓库目录，
        这样同一个仓库的项目级约定对两种会话都生效。
        """
        project_id = session.get("project_id")
        if project_id:
            project = self.store.get_project(project_id)
            if project is not None:
                workspace = str(project.get("workspace") or "").strip()
                if workspace:
                    return workspace
        repo = str(session.get("repo") or "").strip()
        return repo or None

    def _worktree_state(self, session: dict[str, Any]) -> str | None:
        """按 git 现状算 worktree 状态（`active`/`merged`），非 worktree 会话返回 None。

        会话记录里的 `worktree_status` 只是缓存：ship 之后写死成 `merged`，
        但同一会话继续开发会再产生提交，缓存就过期了。凡是需要判断「还能不能
        ship / 要不要确认删除」的地方，都必须问这里而不是读库。
        """
        repo = str(session.get("repo") or "").strip()
        branch = str(session.get("branch") or "").strip()
        if not repo or not branch:
            return None
        path = Path(repo)
        if not self.worktrees.is_git_repo(path):
            return None
        try:
            return self.worktrees.worktree_state(
                repo=path,
                branch=branch,
                base_ref=session.get("base_ref") or "HEAD",
                cached=session.get("worktree_status"),
            )
        except WorktreeError:
            # 分支被手工删掉/引用读不出来：保持缓存状态，不把接口带崩。
            LOGGER.warning("会话 %s 的 worktree 状态无法按 git 判定，沿用缓存", session["id"])
            return None

    def _sync_worktree_state(self, session: dict[str, Any]) -> dict[str, Any]:
        """把 git 现状回写进会话记录；只有真的变了才写库。"""
        state = self._worktree_state(session)
        if state and state != session.get("worktree_status"):
            updated = self.store.set_worktree(session["id"], worktree_status=state)
            if updated is not None:
                return updated
        return session

    def _require_worktree_session(
        self, session_id: str, *, allow_merged: bool = False
    ) -> dict[str, Any]:
        """取一个 worktree 处于 active（或允许已合并）状态的会话记录。

        状态以 git 现状为准：上一次 ship 把缓存置为 `merged` 之后，只要会话里
        又提交了新的改动，这里会把它重新认回 `active`，二次 ship 才不会被拒。
        """
        session = self.store.get_session(session_id)
        if session is None:
            raise NotFound(f"未知会话：{session_id}")
        if not session.get("repo") or not session.get("branch"):
            raise Conflict(
                f"会话 {session_id} 没有活跃的 worktree（状态：{session.get('worktree_status')}）"
            )
        cached = session.get("worktree_status")
        if cached not in {"active", "merged"}:
            raise Conflict(f"会话 {session_id} 没有活跃的 worktree（状态：{cached}）")
        session = self._sync_worktree_state(session)
        state = session.get("worktree_status")
        allowed = state == "active" or (allow_merged and state == "merged")
        if not allowed:
            if state == "merged":
                # 合并过且之后没有新提交：不是错误配置，而是没东西可发。
                raise Conflict(
                    f"会话 {session_id} 的分支 {session['branch']} 没有新的提交可发布"
                    "（上次合并后还没有新改动）。"
                )
            raise Conflict(f"会话 {session_id} 没有活跃的 worktree（状态：{state}）")
        return session

    async def _merge_and_reload(
        self, session: dict[str, Any], repo: Path
    ) -> tuple[dict[str, Any], list[ReloadItemOut], list[str]]:
        """把会话分支合进主仓库并热重载受影响的插件。"""
        status = await asyncio.to_thread(
            self.worktrees.status,
            repo=repo,
            session_id=session["id"],
            branch=session["branch"],
            base_ref=session.get("base_ref") or "HEAD",
            cached_status=session.get("worktree_status"),
        )
        changed = [item["path"] for item in status.files]
        result = await asyncio.to_thread(
            self.worktrees.merge, repo=repo, branch=session["branch"]
        )
        # 刚合并完，分支此刻确实没有待合并的提交：缓存写 merged 是正确的。
        # 之后同一会话再提交，_sync_worktree_state / status 会按 git 现状把它翻回
        # active，所以它不是「一次性写死的终态」。
        self.store.set_worktree(session["id"], worktree_status="merged")

        # 合并后热重载改动过的插件；内核与前端改动只能给出重启/构建提示
        reloaded: list[ReloadItemOut] = []
        warnings: list[str] = []
        plugin_ids = affected_plugin_ids(changed, self._ctx.runtime.plugin_infos(), repo)
        for plugin_id in plugin_ids:
            try:
                await self._ctx.runtime.reload_plugin(plugin_id)
                reloaded.append(ReloadItemOut(id=plugin_id, ok=True))
            except Exception as exc:  # noqa: BLE001 - 重载失败不改写合并结果
                reloaded.append(ReloadItemOut(id=plugin_id, ok=False, error=str(exc)))
                warnings.append(f"插件 {plugin_id} 重载失败：{exc}")
        if any(path.startswith("src/portico/kernel/") for path in changed):
            warnings.append("改动包含内核代码：需要重启网关进程才会生效。")
        if any(path.startswith("web/") for path in changed):
            warnings.append("改动包含前端源码：需要 npm run build 重新生成产物。")
        return result, reloaded, warnings

    def _release_target(self, repo: Path) -> str:
        """发布工具只允许在 main/master 上落合并与 tag。"""
        target = self.worktrees.current_branch(repo)
        if target in ("", "HEAD"):
            raise Conflict("主仓库处于 detached HEAD，无法发布。")
        if target not in {"main", "master"}:
            raise Conflict(f"主仓库当前分支是 {target}，发布只允许 main/master。")
        return target

    def _require_release_repo(self, session_id: str) -> tuple[dict[str, Any], Path, str]:
        """push/tag 的前置条件：会话分支已合并、主仓库干净、当前分支是 main/master。"""
        session = self._require_worktree_session(session_id, allow_merged=True)
        state = str(session.get("worktree_status") or "")
        if state != "merged":
            raise Conflict(
                f"会话分支还没有合并到主分支（状态：{state}）；先调用 git_merge。"
            )
        repo = Path(session["repo"])
        target = self._release_target(repo)
        if not self.worktrees.repo_is_clean(repo):
            raise Conflict(f"主仓库有未提交的改动（{target}），先提交或暂存再发布。")
        return session, repo, target

    async def _git_merge(self, session_id: str) -> MergeOut:
        """只做本地合并：--no-ff 合进主仓库，不推送、不打 tag。"""
        session = self._require_worktree_session(session_id)
        repo = Path(session["repo"])
        self._release_target(repo)
        result, reloaded, warnings = await self._merge_and_reload(session, repo)
        return MergeOut(
            session_id=session_id,
            target=str(result["target"]),
            branch=str(result["branch"]),
            summary=str(result["summary"]),
            reloaded=reloaded,
            warnings=warnings,
        )

    async def _git_push_main(self, session_id: str) -> dict[str, Any]:
        """只推送主仓库当前分支；合并与打 tag 由其它工具负责。"""
        _, repo, target = self._require_release_repo(session_id)
        pushed = await asyncio.to_thread(
            self.worktrees.push, repo=repo, refspec=f"HEAD:refs/heads/{target}"
        )
        return {
            "session_id": session_id,
            "target": target,
            "pushed": True,
            "output": str(pushed.get("output") or ""),
        }

    async def _git_tag(self, session_id: str) -> dict[str, Any]:
        """只在已推送的 main HEAD 上打下一个 patch tag 并推送。"""
        _, repo, target = self._require_release_repo(session_id)
        head = self.worktrees.rev_parse(repo=repo, ref="HEAD")
        remote = self.worktrees.rev_parse(repo=repo, ref=f"refs/remotes/origin/{target}")
        if not head:
            raise Conflict("主仓库 HEAD 读不出来，无法打 tag。")
        if not remote:
            raise Conflict(f"还没有 origin/{target} 的远端记录；先调用 git_push_main。")
        if remote != head:
            raise Conflict(f"主仓库 HEAD 与 origin/{target} 不一致；先调用 git_push_main。")
        tag_name = await asyncio.to_thread(self.worktrees.next_release_tag, repo=repo)
        await asyncio.to_thread(
            self.worktrees.create_tag,
            repo=repo,
            tag=tag_name,
            message=f"ZPortico {tag_name}",
        )
        try:
            await asyncio.to_thread(
                self.worktrees.push, repo=repo, refspec=f"refs/tags/{tag_name}"
            )
        except Exception:
            # tag 推不上去时删掉本地 tag：否则下次调用会把它当成“已存在的版本”
            # 再 +1，直接跳过这个版本。
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.worktrees.delete_tag, repo=repo, tag=tag_name)
            raise
        return {
            "session_id": session_id,
            "target": target,
            "head": head,
            "tag": tag_name,
        }

    async def _ship_session(self, session_id: str, *, push: bool, tag: bool) -> ShipOut:
        """REST 兼容的一键发布：合并 main → 推送远端 → 打 tag 并推送。

        agent 侧已经拆成 `git_merge` / `git_push_main` / `git_tag`，这里只保留给
        人工或脚本的旧接口，内部语义不变。

        发布前检查不再由网关内置：项目根 AGENTS.md 约定让 agent 自己跑
        pytest/tsc/vitest/build（或部署方在 AGENTS.md 里写清单）。
        """
        session = self._require_worktree_session(session_id)
        repo = Path(session["repo"])
        result, reloaded, warnings = await self._merge_and_reload(session, repo)
        target = str(result["target"])
        pushed = False
        push_output = ""
        push_error: str | None = None
        tag_name: str | None = None
        if push:
            try:
                pushed_result = await asyncio.to_thread(
                    self.worktrees.push, repo=repo, refspec=f"HEAD:refs/heads/{target}"
                )
                pushed = True
                push_output = str(pushed_result.get("output") or "")
            except Exception as exc:  # noqa: BLE001 - 合并已成功，推送失败要如实返回
                push_error = f"推送到远端失败：{exc}"
                warnings.append(push_error)
        if pushed and tag:
            try:
                tag_name = await asyncio.to_thread(self.worktrees.next_release_tag, repo=repo)
                await asyncio.to_thread(
                    self.worktrees.create_tag,
                    repo=repo,
                    tag=tag_name,
                    message=f"ZPortico {tag_name}",
                )
                await asyncio.to_thread(
                    self.worktrees.push, repo=repo, refspec=f"refs/tags/{tag_name}"
                )
                warnings.append(f"已推送 tag {tag_name}（会触发 CI 构建镜像）")
            except Exception as exc:  # noqa: BLE001
                push_error = f"打 tag / 推送标签失败：{exc}"
                warnings.append(push_error)
        return ShipOut(
            merge=MergeOut(
                session_id=session_id,
                target=target,
                branch=result["branch"],
                summary=result["summary"],
                reloaded=reloaded,
                warnings=warnings,
            ),
            pushed=pushed,
            push_output=push_output,
            tag=tag_name,
            push_error=push_error,
        )

    async def _setup_worktree(
        self, session_id: str, *, repo: Path, base_ref: str | None
    ) -> dict[str, Any]:
        """给绑定仓库的会话开 worktree；失败降级为目录工作区（状态 degraded）。"""
        try:
            info = await asyncio.to_thread(
                self.worktrees.create, repo=repo, session_id=session_id, base_ref=base_ref
            )
        except (WorktreeError, WorktreeConflict, InvalidRequest) as exc:
            LOGGER.warning("会话 %s 的 worktree 创建失败，降级为目录工作区：%s", session_id, exc)
            return self.store.set_worktree(
                session_id,
                workspace=str(repo),
                branch=None,
                base_ref=base_ref,
                worktree_status="degraded",
            )  # type: ignore[return-value]
        session = self.store.set_worktree(  # type: ignore[return-value]
            session_id,
            workspace=info.worktree,
            branch=info.branch,
            base_ref=info.base_ref,
            worktree_status="active",
        )
        # 共享环境：只做链接与变量注入，不安装、不阻断；失败记一条事件。
        provider = self._project_env
        if provider is not None and session is not None and session.get("project_id"):
            try:
                # 同步调用：attach 只做软链与变量注入（毫秒级），且 store 的连接是
                # 线程绑定的，不能丢进线程池。
                data = provider.attach_session(session_id)
            except Exception:  # noqa: BLE001 - 环境接不上不能拖垮建会话
                LOGGER.exception("共享环境 attach 失败（%s）", session_id)
                data = None
            agent_cfg = getattr(getattr(self._ctx, "runtime", None), "config", None)
            agent_cfg = getattr(agent_cfg, "agent", None)
            if (
                data
                and data.get("enabled")
                and data.get("pending")
                and bool(getattr(agent_cfg, "env_build_on_attach", True))
            ):
                task = asyncio.create_task(
                    self._prebuild_env(session_id, tuple(data["pending"]))
                )
                self._env_tasks.add(task)
                task.add_done_callback(self._env_tasks.discard)
        return session

    async def _prebuild_env(self, session_id: str, steps: tuple[str, ...]) -> None:
        """首次 attach 后在后台把缺的步骤建好；失败只记日志，不打扰这一轮。"""
        provider = self._project_env
        if provider is None:
            return
        runner_provider = None
        with contextlib.suppress(Exception):
            runner_provider = self._ctx.capabilities.get("env_runner")
        if runner_provider is None:
            return
        runner = runner_provider.make_runner()
        for step in steps:
            try:
                result = await provider.build_step(session_id, step, runner)
            except Exception:  # noqa: BLE001 - 后台任务不能把异常抛到事件循环
                LOGGER.exception("后台预构建失败（%s/%s）", session_id, step)
                return
            if not result.get("ok"):
                LOGGER.info(
                    "后台预构建未完成（%s/%s）：%s", session_id, step, result.get("error")
                )
                return

    # ---------- 助手消息落库 ----------

    async def _on_llm_completed(self, name: str, payload: dict[str, Any]) -> None:
        """按 request_id 把这一轮产出的条目写回会话（失败与取消也要落库）。

        条目按发生顺序落：助手正文、工具调用、工具结果。工具调用与结果必须成对，
        否则下一次请求厂商会直接 400。推理内容不落库——正文里已经有了。
        """
        request_id = str(payload.get("request_id") or "")
        # 不 pop：本轮结束后 _record_events 还要用 pending 里的轨迹事件与 turn_id；
        # 真正的清理在那边 finally 里做。
        pending = self._pending.get(request_id)
        if pending is None:
            return
        usage = payload.get("usage")
        status = str(payload.get("status") or "completed")
        parent_id = pending.get("parent_id")
        written = False
        raw_items = [raw for raw in (payload.get("items") or []) if isinstance(raw, dict)]
        # 本轮新条目落库时分配的 seq，按落库顺序；延后落库的候选靠它把
        # 「压到第几条」映射成 messages.seq。
        persisted_seqs: list[int] = []
        # 已经产生的条目本身是「已完成」的：正文、工具调用、工具结果都真的发生过，
        # 文件也真的改了。轮次级的失败/取消另由一条标记消息承担——
        # 否则界面上每一条正文都会挂一个同样的错误条（一轮几百条时没法看）。
        item_status = "completed"
        # 「只回计划就收尾」：给最后一条有正文的助手消息打标记。这不是失败，
        # 只是告诉界面「这一轮停在半句，模型没有继续调工具」。
        suspicious_meta: dict[str, Any] = {}
        suspicious_tail = -1
        if pending.get("suspicious_end"):
            suspicious_meta = {
                "suspicious_end": True,
                "dangling_nudges": int(pending.get("dangling_nudges") or 0),
            }
            for index in range(len(raw_items) - 1, -1, -1):
                raw = raw_items[index]
                if str(raw.get("type") or "message") != "message":
                    continue
                if str(raw.get("role") or "assistant") != "assistant":
                    continue
                parts = [part for part in raw.get("content") or [] if isinstance(part, dict)]
                if any(str(part.get("text") or "").strip() for part in parts):
                    suspicious_tail = index
                    break
        try:
            for index, raw in enumerate(raw_items):
                kind = str(raw.get("type") or "message")
                if kind == "message":
                    role = str(raw.get("role") or "assistant")
                    if role == "assistant":
                        # 只有助手条目能占用这一轮的气泡 id 与 usage（判据 5）。
                        ident = (
                            pending["message_id"] if not pending.get("assistant_written") else None
                        )
                        pending["assistant_written"] = True
                        item_usage = usage
                    else:
                        # 注入的 user 消息（插话 / goal round）：带自己的标识落库，
                        # 不占助手气泡、不带 usage——否则一条插话会顶掉这一轮的回答。
                        ident = str(raw.get("id") or "") or None
                        item_usage = None
                    content = list(raw.get("content") or [])
                    item_meta: dict[str, Any] = (
                        _failure_meta(payload.get("error"), status=status)
                        if not content and status != "completed"
                        else {}
                    )
                    if index == suspicious_tail:
                        item_meta = {**item_meta, **suspicious_meta}
                    # 条目的 vendor 标记要落库：预算账单靠 `portico.kind` 在回放时
                    # 被过滤（只给人看），丢了标记就会被当成助手说过的话再发回模型。
                    if raw.get("vendor"):
                        item_meta = {**item_meta, "vendor": raw["vendor"]}
                    entry = self.store.add_item(
                        session_id=pending["session_id"],
                        item_type="message",
                        role=role,
                        content=content,
                        # 正文为空的一轮（失败/取消）也要带上原因：界面显示得出来。
                        meta=item_meta,
                        parent_id=parent_id,
                        usage=item_usage,
                        status=item_status,
                        message_id=ident,
                        turn_id=pending.get("turn_id"),
                    )
                    _remember_seq(persisted_seqs, entry)
                    written = True
                elif kind in ("function_call", "function_call_output"):
                    entry = self.store.add_item(
                        session_id=pending["session_id"],
                        item_type=kind,
                        role="assistant" if kind == "function_call" else "tool",
                        content=list(raw.get("content") or []),
                        meta={
                            "call_id": raw.get("call_id"),
                            "name": raw.get("name"),
                            "arguments": raw.get("arguments"),
                            "vendor": raw.get("vendor") or {},
                        },
                        parent_id=parent_id,
                        status=item_status,
                        turn_id=pending.get("turn_id"),
                    )
                    _remember_seq(persisted_seqs, entry)
                    written = True
            if status in ("failed", "cancelled"):
                # 失败/取消的一轮：已经产生的条目留在上面（那是这一轮做过的事），
                # 这里补一条「失败标记」——正文是空的，只带原因：
                # 界面据此告诉用户到底出了什么事（光有状态用户只看到「什么都没发生」）。
                # 这条消息不带任何信息，下次请求时会被历史过滤丢掉（严格厂商
                # 遇到「既没有正文、也没有 tool_calls」的助手消息直接 400）。
                self.store.add_item(
                    session_id=pending["session_id"],
                    item_type="message",
                    role="assistant",
                    content=[],
                    meta=_failure_meta(payload.get("error"), status=status),
                    parent_id=parent_id,
                    # usage 只由第一条助手条目承担：上面已经写过就不要再带一份，
                    # 否则这一轮的 token 会被记两遍（用量页的单轮数字直接翻倍）。
                    usage=None if pending.get("assistant_written") else usage,
                    status=status,
                    # 整轮一条正文都没产出时，这条标记顶替待生成气泡的位置。
                    message_id=None if pending.get("assistant_written") else pending["message_id"],
                    turn_id=pending.get("turn_id"),
                )
                written = True
            if not written:
                # 取消或失败的一轮可能一个条目都没产出，但仍然要留一条记录：
                # 否则「这一轮开始了却没结果」在会话里完全看不见。
                # 记录里带上失败原因：界面据此告诉用户到底出了什么事
                # （正文是空的，光有一条记录用户只看到「什么都没发生」）。
                self.store.add_item(
                    session_id=pending["session_id"],
                    item_type="message",
                    role="assistant",
                    content=[],
                    meta=_failure_meta(payload.get("error"), status=status),
                    parent_id=parent_id,
                    usage=usage,
                    status=status,
                    message_id=pending["message_id"],
                    turn_id=pending.get("turn_id"),
                )
            # 延后落库：本轮新条目已经拿到 seq，把压缩插件留下的候选补提交。
            candidate = pending.get("surface_candidate")
            if candidate:
                self._commit_deferred_surface(
                    str(pending["session_id"]), candidate, persisted_seqs
                )
            self.store.touch_session(pending["session_id"])
        except Exception as exc:  # noqa: BLE001
            # 以前这里是 WARNING 且不落任何标记：条目写不进去时这一轮照样「完成」，
            # 线上表现为「执行继续、消息全丢」（2026-12-24 的那一轮）。
            LOGGER.exception("写入助手条目失败（session=%s）：%s", pending["session_id"], exc)
            pending["write_failed"] = str(exc)

    # ---------- 路由 ----------

    def _build_router(self) -> APIRouter:
        router = APIRouter(
            route_class=UniformErrorRoute,
            dependencies=[Depends(_assign_request_id)],
        )
        cfg: Config = self._ctx.config
        runtime = self._ctx.runtime

        @router.get("/auth/status", response_model=AuthOut, summary="登录状态")
        async def auth_status(request: Request) -> AuthOut:
            return AuthOut(enabled=auth_enabled(), authenticated=is_authenticated(request))

        @router.post("/auth/login", response_model=AuthOut, summary="密码登录")
        async def auth_login(request: Request, body: LoginIn, response: Response) -> AuthOut:
            password = auth_password()
            if not password:
                return AuthOut(enabled=False, authenticated=True)
            ip = request.client.host if request.client else "unknown"
            _login_guard(ip)
            if not hmac.compare_digest(password, body.password):
                _login_failed(ip)
                raise AuthError("密码错误")
            _login_succeeded(ip)
            token, max_age = issue_session(password)
            response.set_cookie(
                COOKIE_NAME,
                token,
                max_age=max_age,
                httponly=True,
                samesite="lax",
                secure=cookie_secure(),
                path="/",
            )
            return AuthOut(enabled=True, authenticated=True)

        @router.post("/auth/logout", response_model=AuthOut, summary="退出登录")
        async def auth_logout(response: Response) -> AuthOut:
            response.delete_cookie(COOKIE_NAME, path="/")
            return AuthOut(enabled=auth_enabled(), authenticated=False)

        @router.get("/health", response_model=HealthOut, summary="健康检查")
        async def health(request: Request) -> HealthOut:
            infos = runtime.plugin_infos()
            return HealthOut(
                status="ok",
                version=__version__,
                chat_protocol=CHAT_PROTOCOL,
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
                context_windows=described.get("context_windows") or {},
                model_caps=described.get("model_caps") or {},
            )

        @router.get("/projects", response_model=ProjectsOut, summary="项目列表")
        async def list_projects(request: Request) -> ProjectsOut:
            return ProjectsOut(items=[ProjectOut(**item) for item in self.store.list_projects()])

        @router.get("/projects/{project_id}", response_model=ProjectOut, summary="项目详情")
        async def get_project(request: Request, project_id: str) -> ProjectOut:
            project = self.store.get_project(project_id)
            if project is None:
                raise NotFound(f"未知项目：{project_id}")
            return ProjectOut(**project)

        @router.get("/projects/{project_id}/env", summary="项目共享环境状态")
        async def project_env_status(request: Request, project_id: str) -> dict[str, Any]:
            project = self.store.get_project(project_id)
            if project is None:
                raise NotFound(f"未知项目：{project_id}")
            service = ProjectEnvService(runtime.config.agent)
            try:
                return service.status(project_id=project_id, repo=Path(project["workspace"]))
            except Exception as exc:  # noqa: BLE001 - 状态接口不把整页拖挂
                return {"enabled": False, "error": str(exc)}

        @router.post("/projects/{project_id}/env/repair", summary="重建项目共享环境")
        async def repair_project_env(
            request: Request, project_id: str, body: ProjectEnvRepair
        ) -> dict[str, Any]:
            project = self.store.get_project(project_id)
            if project is None:
                raise NotFound(f"未知项目：{project_id}")
            service = ProjectEnvService(runtime.config.agent)
            if not service.enabled:
                raise InvalidRequest("共享环境未开启（agent.env_mode=off）")
            runner_provider = self._ctx.capabilities.get("env_runner")
            if runner_provider is None:
                raise InvalidRequest("env 插件未启用，无法执行构建")
            runner = runner_provider.make_runner()
            repo = Path(project["workspace"])
            plan = service.plan(repo)
            targets = [body.step] if body.step else [step.name for step in plan.steps]
            if not targets:
                return {"results": [], "message": "清单里没有可构建的步骤"}
            results: list[dict[str, Any]] = []
            for step in targets:
                result = await asyncio.to_thread(
                    service.build,
                    project_id=project_id,
                    repo=repo,
                    worktree=repo,
                    step_name=step,
                    runner=runner,
                    force=body.force,
                )
                results.append(result.as_dict())
                if not result.ok:
                    break
            return {"results": results}

        @router.post(
            "/projects",
            response_model=ProjectOut,
            status_code=201,
            summary="新建项目（绑定工作区并拉取代码仓）",
            responses=ERROR_RESPONSES,
        )
        async def create_project(request: Request, body: ProjectCreate) -> ProjectOut:
            agent = runtime.config.agent
            repo_url = body.repo_url.strip()
            if not repo_url:
                raise InvalidRequest("repo_url 不能为空")
            workspace = resolve_allowed_target(body.workspace, agent.allowed_roots)
            await _sync_project_workspace(workspace, repo_url, agent.git_mirror)
            name = (body.name or "").strip()
            if not name:
                name = Path(repo_url.rstrip("/")).name
                if name.endswith(".git"):
                    name = name[:-4]
                name = name or workspace.name
            project = self.store.create_project(
                name=name, workspace=str(workspace), repo_url=repo_url
            )
            access = self._access_control()
            if access is not None and body.work_token_ids:
                try:
                    access.bind_project(str(project["id"]), list(body.work_token_ids))
                except Exception:
                    # 绑定失败不能留下「建了项目但授权没落」的半成品。
                    with contextlib.suppress(Exception):
                        self.store.delete_project(str(project["id"]))
                    raise
            return ProjectOut(**project)

        @router.post(
            "/projects/{project_id}/sync",
            response_model=ProjectSyncOut,
            summary="同步项目仓库（服务端 fetch + pull --ff-only）",
            responses=ERROR_RESPONSES,
        )
        async def sync_project(request: Request, project_id: str) -> ProjectSyncOut:
            del request
            project = self.store.get_project(project_id)
            if project is None:
                raise NotFound(f"未知项目：{project_id}")
            workspace = Path(project["workspace"])
            await _sync_project_workspace(
                workspace, str(project["repo_url"]), runtime.config.agent.git_mirror
            )
            head = await asyncio.to_thread(self.worktrees.head_sha, workspace)
            updated = self.store.touch_project(project_id) or project
            return ProjectSyncOut(project=ProjectOut(**updated), head=head)

        def _project_instructions_path(project: dict[str, Any]) -> Path:
            return Path(project["workspace"]) / "AGENTS.md"

        def _read_project_instructions(
            project: dict[str, Any],
        ) -> ProjectInstructionsOut:
            path = _project_instructions_path(project)
            text = ""
            exists = False
            if path.is_file():
                exists = True
                text = path.read_bytes()[:INSTRUCTION_MAX_BYTES].decode("utf-8", errors="replace")
            return ProjectInstructionsOut(
                project_id=project["id"], path=str(path), exists=exists, text=text
            )

        @router.get(
            "/projects/{project_id}/instructions",
            response_model=ProjectInstructionsOut,
            summary="读取项目根 AGENTS.md（面板配置入口）",
            responses=ERROR_RESPONSES,
        )
        async def get_project_instructions(
            request: Request, project_id: str
        ) -> ProjectInstructionsOut:
            del request
            project = self.store.get_project(project_id)
            if project is None:
                raise NotFound(f"未知项目：{project_id}")
            return await asyncio.to_thread(_read_project_instructions, project)

        @router.put(
            "/projects/{project_id}/instructions",
            response_model=ProjectInstructionsOut,
            summary="写入项目根 AGENTS.md（下一轮请求立即生效）",
            responses=ERROR_RESPONSES,
        )
        async def put_project_instructions(
            request: Request, project_id: str, body: ProjectInstructionsIn
        ) -> ProjectInstructionsOut:
            del request
            project = self.store.get_project(project_id)
            if project is None:
                raise NotFound(f"未知项目：{project_id}")
            workspace = Path(project["workspace"])
            if not workspace.is_dir():
                raise InvalidRequest(f"项目目录不存在：{workspace}")
            encoded = body.text.encode("utf-8")
            if len(encoded) > INSTRUCTION_MAX_BYTES:
                raise InvalidRequest(
                    f"AGENTS.md 超过 {INSTRUCTION_MAX_BYTES // 1024} KiB 上限"
                )
            path = _project_instructions_path(project)

            def _write() -> None:
                tmp = path.with_name(".AGENTS.md.tmp")
                tmp.write_bytes(encoded)
                os.replace(tmp, path)

            await asyncio.to_thread(_write)
            self.store.touch_project(project_id)
            return await asyncio.to_thread(_read_project_instructions, project)

        def _project_agent_out(project_id: str) -> ProjectAgentOut:
            """项目覆盖 + 全局默认 + 最终生效值，一次给全界面要显示的东西。"""
            project = self.store.get_project(project_id)
            if project is None:
                raise NotFound(f"未知项目：{project_id}")
            agent_cfg = runtime.config.agent
            allow_relax = bool(getattr(agent_cfg, "allow_project_relax", False))
            overrides = effective_policy(
                agent_cfg, project.get("agent"), allow_relax=allow_relax
            )
            return ProjectAgentOut(
                project_id=project_id,
                overrides=overrides,
                inherited=inherited_values(agent_cfg),
                effective=resolved_values(
                    agent_cfg, project.get("agent"), allow_relax=allow_relax
                ),
                allow_relax=allow_relax,
                fields=list(PROJECT_POLICY_FIELDS),
            )

        @router.get(
            "/projects/{project_id}/agent",
            response_model=ProjectAgentOut,
            summary="读取项目级沙箱权限覆盖（含全局继承值与最终生效值）",
            responses=ERROR_RESPONSES,
        )
        async def get_project_agent(request: Request, project_id: str) -> ProjectAgentOut:
            del request
            return _project_agent_out(project_id)

        @router.put(
            "/projects/{project_id}/agent",
            response_model=ProjectAgentOut,
            summary="写入项目级沙箱权限覆盖（空对象 = 清除，下一轮工具调用即生效）",
            responses=ERROR_RESPONSES,
        )
        async def put_project_agent(
            request: Request, project_id: str, body: ProjectAgentIn
        ) -> ProjectAgentOut:
            _require_local_origin(request)
            project = self.store.get_project(project_id)
            if project is None:
                raise NotFound(f"未知项目：{project_id}")
            agent_cfg = runtime.config.agent
            allow_relax = bool(getattr(agent_cfg, "allow_project_relax", False))
            try:
                cleaned = validate_project_policy(
                    body.agent, agent_cfg, allow_relax=allow_relax
                )
                ProjectPolicyService.check_mask_paths(cleaned.get("secret_masks"))
                # 额外授权目录必须真实存在且是目录：写错路径当场报错，
                # 否则工具侧会静默退回「只有工作区」，界面上看不出来。
                ProjectPolicyService.check_extra_roots(
                    {field: cleaned.get(field) for field in EXTRA_ROOT_FIELDS}
                )
            except (ProjectPolicyError, ValueError) as exc:
                raise InvalidRequest(str(exc)) from exc
            updated = self.store.set_project_agent(project_id, cleaned)
            if updated is None:  # pragma: no cover - 上面刚查过，只有并发删除会走到
                raise NotFound(f"未知项目：{project_id}")
            return _project_agent_out(project_id)

        @router.get(
            "/workspaces",
            response_model=WorkspacesOut,
            summary="允许的工作区（allowed roots 及一级子目录）",
        )
        async def list_workspaces(request: Request) -> WorkspacesOut:
            agent = runtime.config.agent
            roots = resolve_allowed_roots(agent.allowed_roots)
            items: list[WorkspaceRootOut] = []
            for root in roots:
                children: list[WorkspaceChild] = []
                if root.is_dir():
                    for entry in sorted(root.iterdir()):
                        if not entry.is_dir() or entry.name.startswith("."):
                            continue
                        if is_sensitive_path(entry):
                            continue
                        children.append(
                            WorkspaceChild(
                                name=entry.name,
                                path=str(entry),
                                is_repo=is_git_repo(entry),
                            )
                        )
                items.append(
                    WorkspaceRootOut(
                        path=str(root),
                        name=root.name or str(root),
                        exists=root.is_dir(),
                        children=children,
                    )
                )
            return WorkspacesOut(
                items=items, default=default_workspace(agent.allowed_roots, agent.default_workspace)
            )

        @router.get(
            "/skills",
            response_model=SkillListOut,
            summary="技能目录（工作区覆盖用户覆盖自带）",
        )
        async def list_skills(
            request: Request,
            session_id: str | None = Query(default=None, description="按会话工作区发现技能"),
        ) -> SkillListOut:
            service = runtime.capabilities.get(SKILLS_CAPABILITY)
            if service is None:
                return SkillListOut(items=[], available=False)
            workspace = None
            if session_id:
                session = self.store.get_session(session_id)
                if session is None:
                    raise NotFound(f"未知会话：{session_id}")
                workspace = session.get("workspace")
            return SkillListOut(
                items=[SkillOut(**item) for item in service.list(workspace)],
                upload_dir=str(service.user_dir),
            )

        @router.post(
            "/skills",
            response_model=SkillInstallOut,
            status_code=201,
            summary="上传安装技能（.zip 或 SKILL.md 原始字节）",
            responses=ERROR_RESPONSES,
        )
        async def install_skill(
            request: Request,
            overwrite: bool = Query(default=False, description="允许覆盖同名技能"),
        ) -> SkillInstallOut:
            # 上传会往 ~/.ade/skills 落盘，和写设置同类：只允许本机界面直接发起。
            _require_local_origin(request)
            service = runtime.capabilities.get(SKILLS_CAPABILITY)
            if service is None:
                raise InvalidRequest("skills 插件未启用。")
            raw_name = _decode_filename(request.headers.get("x-portico-filename") or "")
            if not raw_name:
                raise InvalidRequest("缺少文件名（请求头 X-Portico-Filename）")
            chunks: list[bytes] = []
            total = 0
            async for chunk in request.stream():
                total += len(chunk)
                if total > SKILL_UPLOAD_MAX_BYTES:
                    raise InvalidRequest(
                        f"技能包超过 {SKILL_UPLOAD_MAX_BYTES // 1024 // 1024} MB 上限"
                    )
                chunks.append(chunk)
            try:
                result = service.install(raw_name, b"".join(chunks), overwrite=overwrite)
            except ValueError as exc:
                raise InvalidRequest(str(exc)) from exc
            return SkillInstallOut(**result)

        @router.delete(
            "/skills/{name}",
            response_model=SkillUpdateOut,
            summary="删除上传的技能（工作区与自带技能只读）",
            responses=ERROR_RESPONSES,
        )
        async def delete_skill(request: Request, name: str) -> SkillUpdateOut:
            _require_local_origin(request)
            service = runtime.capabilities.get(SKILLS_CAPABILITY)
            if service is None:
                raise InvalidRequest("skills 插件未启用。")
            try:
                # 不开线程：解压/删除都是本地小文件操作，而技能启停表用的是
                # 单线程 sqlite 连接（跨线程会 ProgrammingError）。
                result = service.delete(name)
            except ValueError as exc:
                raise InvalidRequest(str(exc)) from exc
            return SkillUpdateOut(name=str(result["name"]), enabled=False)

        @router.put(
            "/skills/{name}",
            response_model=SkillUpdateOut,
            summary="启用 / 停用技能",
            responses=ERROR_RESPONSES,
        )
        async def set_skill_enabled(
            request: Request,
            name: str,
            body: SkillUpdateIn,
        ) -> SkillUpdateOut:
            _require_local_origin(request)
            service = runtime.capabilities.get(SKILLS_CAPABILITY)
            if service is None:
                raise InvalidRequest("skills 插件未启用。")
            try:
                result = service.set_enabled(name, body.enabled)
            except ValueError as exc:
                raise InvalidRequest(str(exc)) from exc
            return SkillUpdateOut(**result)

        @router.get("/sessions", response_model=SessionListOut, summary="会话列表")
        async def list_sessions(
            request: Request,
            cursor: str | None = Query(default=None, description="游标"),
            limit: int = Query(default=cfg.default_session_limit, ge=1, le=cfg.max_page_size),
            q: str | None = Query(
                default=None, description="搜索会话标题或消息正文（去空白后为空视为不传）"
            ),
            folder_id: str | None = Query(
                default=None, description="只看某个归档目录里的会话（系统按周建的目录）"
            ),
            archived: bool = Query(
                default=False, description="只看归档会话（不带 folder_id 时按时间跨目录）"
            ),
        ) -> SessionListOut:
            del request
            items, next_cursor = self.store.list_sessions(
                cursor=cursor, limit=limit, q=q, folder_id=folder_id, archived=archived
            )
            return SessionListOut(items=items, next_cursor=next_cursor)

        @router.get(
            "/session-folders",
            response_model=SessionFoldersOut,
            summary="归档目录列表（系统创建，只读）",
        )
        async def list_session_folders(
            request: Request,
            scope: str | None = Query(
                default=None, description="只看某个项目的目录；'' = 普通对话的系统级目录"
            ),
            parent_id: str | None = Query(
                default=None,
                description=(
                    "按层级取：不传 = 周目录 + 项目目录全给（前端自己拼树）；"
                    "传周目录 id = 只给这一周下的项目目录"
                ),
            ),
            level: str | None = Query(
                default=None,
                description="`week` = 只要周目录（第一层）；与 parent_id 二选一",
                pattern="^(week)?$",
            ),
        ) -> SessionFoldersOut:
            del request
            if level == "week":
                folders = self.store.list_folders(scope=scope, parent_id=None)
            elif parent_id is None:
                # 不分层 = 周目录 + 项目目录一起给：侧栏一次拉完自己拼树，省一轮请求。
                folders = self.store.list_folders(scope=scope)
            else:
                folders = self.store.list_folders(scope=scope, parent_id=parent_id)
            return SessionFoldersOut(items=[SessionFolderOut(**item) for item in folders])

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
            agent = runtime.config.agent
            workspace: str | None = None
            repo: str | None = None
            session_id: str | None = None
            project_id = body.project_id
            if project_id:
                project = self.store.get_project(project_id)
                if project is None:
                    raise NotFound(f"未知项目：{project_id}")
                if body.workspace or body.repo:
                    raise InvalidRequest("项目会话的工作区与代码仓由项目决定")
                workspace = project["workspace"]
                repo = project["workspace"]
                if not is_git_repo(Path(repo)):
                    raise InvalidRequest(f"项目工作区不是 git 仓库：{repo}")
            elif body.workspace or body.repo:
                # 兼容旧客户端：显式指定工作区 / 仓库时保留原行为。
                if body.workspace:
                    workspace = str(resolve_workspace(body.workspace, agent.allowed_roots))
                if body.repo:
                    repo_path = resolve_workspace(body.repo, agent.allowed_roots)
                    if not is_git_repo(repo_path):
                        raise InvalidRequest(f"绑定的目录不是 git 仓库：{body.repo}")
                    repo = str(repo_path)
                    workspace = workspace or repo
                elif workspace and is_git_repo(Path(workspace)):
                    # 旧客户端：显式给一个 git 工作区时，仍自动开 worktree。
                    repo = workspace
            else:
                # 普通对话：以默认工作区为根，每会话一个 sessions/<id> 目录。
                root = default_workspace(agent.allowed_roots, agent.default_workspace)
                if root:
                    session_id = new_id("sess")
                    session_dir = Path(root) / "sessions" / session_id
                    try:
                        session_dir.mkdir(parents=True, exist_ok=True)
                    except OSError as exc:
                        raise InvalidRequest(f"无法创建会话工作区：{exc}") from exc
                    workspace = str(session_dir)
                # 没有配置默认工作区时保持 workspace=None（测试/最小配置可用）。
            if body.graph_model_id:
                engine = runtime.capabilities.get(GRAPH_ENGINE_CAPABILITY)
                if engine is None or engine.get_model(body.graph_model_id) is None:
                    raise InvalidRequest(f"未知图模型：{body.graph_model_id}")
            session = self.store.create_session(
                session_id=session_id,
                title=body.title,
                model=body.model,
                workspace=workspace,
                repo=repo,
                base_ref=body.base_ref,
                project_id=project_id,
            )
            access = self._access_control()
            if access is not None and body.work_token_ids:
                try:
                    access.bind_session(str(session["id"]), list(body.work_token_ids), None)
                except Exception:
                    with contextlib.suppress(Exception):
                        access.purge_scope("session", str(session["id"]))
                    with contextlib.suppress(Exception):
                        self.store.delete_session(str(session["id"]))
                    raise
            if repo:
                # ADE：绑定仓库的会话自动开 worktree；失败降级为目录工作区并在状态里标出。
                session = await self._setup_worktree(
                    session["id"], repo=Path(repo), base_ref=body.base_ref
                )
            if body.graph_model_id:
                engine = runtime.capabilities.get(GRAPH_ENGINE_CAPABILITY)
                if engine is not None:
                    try:
                        engine.bind(session["id"], body.graph_model_id)
                    except Exception as exc:  # noqa: BLE001 - 绑定失败要明确报错
                        raise InvalidRequest(f"绑定图模型失败：{exc}") from exc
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
            # worktree 会话的状态以 git 现状为准（缓存可能停在上一轮的 merged）。
            if session.get("repo") and session.get("branch"):
                session = self._sync_worktree_state(session)
            return SessionOut(**session)

        @router.get(
            "/sessions/{session_id}/files",
            response_model=FileListOut,
            summary="工作区目录列表（跳过敏感与噪声目录）",
            responses=ERROR_RESPONSES,
        )
        async def list_files(
            request: Request,
            session_id: str,
            path: str = Query(default=".", description="相对工作区的目录"),
        ) -> FileListOut:
            session = self.store.get_session(session_id)
            if session is None:
                raise NotFound(f"未知会话：{session_id}")
            workspace = session.get("workspace")
            if not workspace:
                raise InvalidRequest("会话未绑定工作区，没有文件可看。")
            fs = WorkspaceFS(workspace)
            try:
                target = fs.resolve(path)
                entries = fs.list_dir(path)
            except GatewayError:
                raise
            entries_out: list[FileEntryOut] = []
            for entry in entries:
                if entry.name in SENSITIVE_DIR_NAMES or entry.name.startswith(".git"):
                    continue
                if is_sensitive_path(entry.name):
                    continue
                kind = "dir" if entry.is_dir() else "file"
                size = None
                if kind == "file":
                    with contextlib.suppress(OSError):
                        size = entry.stat().st_size
                entries_out.append(
                    FileEntryOut(
                        name=entry.name,
                        path=str(entry.relative_to(fs.root)),
                        type=kind,
                        size=size,
                    )
                )
            entries_out.sort(key=lambda item: (item.type != "dir", item.name.lower()))
            return FileListOut(path=str(target.relative_to(fs.root)), entries=entries_out)

        @router.get(
            "/sessions/{session_id}/file",
            response_model=FileContentOut,
            summary="读工作区里的文本文件（≤1 MiB，二进制拒绝）",
            responses=ERROR_RESPONSES,
        )
        async def read_file(
            request: Request,
            session_id: str,
            path: str = Query(..., description="相对工作区的文件路径"),
        ) -> FileContentOut:
            session = self.store.get_session(session_id)
            if session is None:
                raise NotFound(f"未知会话：{session_id}")
            workspace = session.get("workspace")
            if not workspace:
                raise InvalidRequest("会话未绑定工作区，没有文件可读。")
            fs = WorkspaceFS(workspace)
            target = fs.resolve(path)
            if not target.is_file():
                raise InvalidRequest(f"目标不是文件：{path}")
            data = target.read_bytes()
            if len(data) > 1_048_576:
                raise InvalidRequest("文件超过 1 MiB 上限，请用工具分段查看。")
            if b"\0" in data[:8192]:
                raise InvalidRequest("疑似二进制文件，网页不预览。")
            content = data.decode("utf-8", errors="replace")
            truncated = False
            if len(content) > 200_000:
                content = content[:200_000] + "\n…[内容已截断]"
                truncated = True
            return FileContentOut(
                path=str(target.relative_to(fs.root)),
                content=content,
                size=len(data),
                truncated=truncated,
            )

        @router.get(
            "/sessions/{session_id}/diff",
            response_model=FileDiffOut,
            summary="单个文件的统一 diff（工作树相对基线，含未提交/未跟踪）",
            responses=ERROR_RESPONSES,
        )
        async def file_diff(
            request: Request,
            session_id: str,
            path: str = Query(..., description="相对工作区的文件路径"),
        ) -> FileDiffOut:
            del request
            session = self.store.get_session(session_id)
            if session is None:
                raise NotFound(f"未知会话：{session_id}")
            workspace = session.get("workspace")
            if not workspace:
                raise InvalidRequest("会话未绑定工作区，没有 diff 可看。")
            fs = WorkspaceFS(workspace)
            target = fs.resolve(path)
            if target.is_dir():
                raise InvalidRequest("目标是目录，不能查看单文件 diff")
            rel = str(target.relative_to(fs.root))
            repo = Path(session["repo"]) if session.get("repo") else None
            data = await asyncio.to_thread(
                self.worktrees.diff_file,
                workspace=Path(workspace),
                path=rel,
                repo=repo,
                branch=session.get("branch"),
                base_ref=session.get("base_ref"),
            )
            return FileDiffOut(**data)

        # ---------- 附件（对齐 DSH 的 attachment） ----------
        #
        # 上传走「原始字节 + 头里带文件名」，不用 multipart：FastAPI 的 UploadFile
        # 需要额外依赖 python-multipart，而这里要的只是「边收边落盘」。前端也不必
        # 造 FormData，直接把 File 当 body 发过来即可。

        @router.get(
            "/sessions/{session_id}/attachments",
            response_model=AttachmentListOut,
            summary="会话附件列表",
            responses=ERROR_RESPONSES,
        )
        async def list_attachments(
            request: Request,
            session_id: str,
            limit: int = Query(default=100, ge=1, le=500),
        ) -> AttachmentListOut:
            del request
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            limits = self._attachment_limits()
            rows = self.attachments.list(session_id)[:limit]
            return AttachmentListOut(
                items=[_attachment_out(session_id, row) for row in rows],
                max_bytes=limits.max_bytes,
                max_inline_image_bytes=limits.max_inline_image_bytes,
            )

        @router.post(
            "/sessions/{session_id}/attachments",
            response_model=AttachmentOut,
            status_code=201,
            summary="上传附件（原始字节流式落盘）",
            responses=ERROR_RESPONSES,
        )
        async def upload_attachment(
            request: Request,
            session_id: str,
            filename: str | None = Query(default=None, description="文件名（也可用请求头）"),
        ) -> Response:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            # 和写设置同类：上传会落盘，只允许本机界面直接发起。
            _require_local_origin(request)
            raw_name = filename or _decode_filename(
                request.headers.get("x-portico-filename") or ""
            )
            if not raw_name:
                raise InvalidRequest("缺少文件名（query 的 filename 或请求头 X-Portico-Filename）")
            mime = (
                request.headers.get("x-portico-mime")
                or request.headers.get("content-type")
                or "application/octet-stream"
            )
            saved = await self.attachments.save(
                session_id=session_id,
                filename=raw_name,
                mime_type=mime,
                chunks=request.stream(),
                limits=self._attachment_limits(),
            )
            return JSONResponse(
                status_code=201, content=_attachment_out(session_id, saved).model_dump()
            )

        @router.get(
            "/sessions/{session_id}/attachments/{attachment_id}",
            summary="读取附件字节（图片可内联显示）",
            responses=ERROR_RESPONSES,
        )
        async def get_attachment(
            request: Request,
            session_id: str,
            attachment_id: str,
            download: bool = Query(default=False, description="强制按下载返回"),
        ) -> FileResponse:
            del request
            row = self.attachments.get(session_id, attachment_id)
            if row is None:
                raise NotFound(f"未知附件：{attachment_id}")
            target = self.attachments.file_path(session_id, attachment_id)
            if not target.is_file():
                raise NotFound(f"附件文件已丢失：{attachment_id}")
            # 只有白名单里的图片允许内联：同源下渲染任意 MIME 等于允许上传 HTML 跑脚本。
            inline = not download and row["mime_type"] in INLINE_IMAGE_MIMES
            return FileResponse(
                path=target,
                media_type=row["mime_type"] or "application/octet-stream",
                filename=None if inline else row["filename"],
                headers={
                    "content-disposition": (
                        "inline" if inline else f'attachment; filename*=UTF-8'''
                        f"{_quote_filename(row['filename'])}"
                    ),
                    "x-content-type-options": "nosniff",
                    "cache-control": "private, max-age=31536000, immutable",
                },
            )

        @router.delete(
            "/sessions/{session_id}/attachments/{attachment_id}",
            status_code=204,
            summary="删除附件",
            responses=ERROR_RESPONSES,
        )
        async def delete_attachment(
            request: Request,
            session_id: str,
            attachment_id: str,
        ) -> Response:
            _require_local_origin(request)
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            if not self.attachments.delete(session_id, attachment_id):
                raise NotFound(f"未知附件：{attachment_id}")
            return Response(status_code=204)

        @router.get(
            "/sessions/{session_id}/download",
            summary="下载工作区文件（present 交付卡片）",
            responses=ERROR_RESPONSES,
        )
        async def download_file(
            request: Request,
            session_id: str,
            path: str = Query(..., description="相对工作区的文件路径"),
        ) -> FileResponse:
            del request
            session = self.store.get_session(session_id)
            if session is None:
                raise NotFound(f"未知会话：{session_id}")
            workspace = session.get("workspace")
            if not workspace:
                raise InvalidRequest("会话未绑定工作区，没有文件可下载。")
            if is_sensitive_path(path):
                raise PermissionDenied("不能下载敏感文件。")
            fs = WorkspaceFS(workspace)
            target = fs.resolve(path)
            if not target.is_file():
                raise InvalidRequest(f"目标不是文件：{path}")
            return FileResponse(path=target, filename=target.name)

        @router.get(
            "/sessions/{session_id}/stream",
            summary="会话实时流（多端同步：按 stream_seq 追日志）",
            responses=ERROR_RESPONSES,
        )
        async def session_stream(
            request: Request,
            session_id: str,
            after: int = Query(default=0, ge=0, description="从该 stream_seq 之后开始"),
            types: str | None = Query(default=None, description="只推这些事件类型（逗号分隔）"),
            once: bool = Query(default=False, description="补齐当前积压就结束（不挂长连）"),
        ) -> StreamingResponse:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            latest = self.store.latest_stream_seq(session_id)
            if latest - after > SYNC_LAG_THRESHOLD:
                raise GatewayError(
                    "落后太多，请先用 /events 与 /messages 分页补齐再接入",
                    code="stream_lagging",
                    status=409,
                )
            wanted: list[str] | None = None
            if types:
                parsed = [item.strip() for item in types.split(",") if item.strip()]
                wanted = parsed or None
            else:
                wanted = list(SYNC_DEFAULT_TYPES)
            # Last-Event-ID 与 after 等价：两者都带时取更大的
            header_last = request.headers.get("last-event-id", "").strip()
            if header_last.isdigit():
                after = max(after, int(header_last))

            waiter = self._register_waiter(session_id)
            request_id = new_request_id()

            async def body() -> AsyncIterator[bytes]:
                cursor = after
                try:
                    yield _sse_frame(
                        "stream.ready",
                        {
                            "session_id": session_id,
                            "stream_seq": cursor,
                            "latest_stream_seq": self.store.latest_stream_seq(session_id),
                        },
                        event_id=cursor,
                    )
                    while True:
                        rows = self.store.events_after(
                            session_id, after=cursor, limit=SYNC_CATCHUP_LIMIT, types=wanted
                        )
                        for row in rows:
                            cursor = int(row["stream_seq"])
                            yield _sse_frame(
                                row["type"], self._sync_payload(row), event_id=cursor
                            )
                        if rows:
                            continue  # 还有积压就接着读，不睡
                        if once:
                            return
                        if await request.is_disconnected():
                            return
                        # 先 clear 再查库再等：避免「查空 → 写入 → 再等待」漏唤醒
                        waiter.clear()
                        # 用同一套 types 过滤算「还有没有积压」。不带过滤的
                        # MAX(stream_seq) 会被尾部那些不透传的轨迹事件（turn.end /
                        # step.end）顶住：游标永远追不上，这里就变成 100% CPU 的空转。
                        if self.store.latest_stream_seq(session_id, types=wanted) > cursor:
                            continue
                        try:
                            await asyncio.wait_for(waiter.wait(), timeout=SYNC_HEARTBEAT_S)
                        except TimeoutError:
                            # 心跳顺便判活：会话被删时日志也一起没了，只能这样发现
                            if self.store.get_session(session_id) is None:
                                yield _sse_frame(
                                    "session.deleted",
                                    {"session_id": session_id},
                                    event_id=cursor,
                                )
                                return
                            yield b": ping\n\n"
                finally:
                    self._unregister_waiter(session_id, waiter)

            return StreamingResponse(body(), headers=_sse_headers(request_id))

        @router.get(
            "/sessions/{session_id}/worktree",
            response_model=WorktreeStatusOut,
            summary="会话的 worktree 状态（分支 / 脏标记 / diff 统计）",
            responses=ERROR_RESPONSES,
        )
        async def get_worktree_status(request: Request, session_id: str) -> WorktreeStatusOut:
            # 已合并的会话仍然允许看状态：面板要展示「已合并」并只列未提交改动。
            session = self._require_worktree_session(session_id, allow_merged=True)
            status = await asyncio.to_thread(
                self.worktrees.status,
                repo=Path(session["repo"]),
                session_id=session_id,
                branch=session["branch"],
                base_ref=session.get("base_ref") or "HEAD",
                cached_status=session.get("worktree_status"),
            )
            # 分支上一轮 ship 后又有新提交时，把缓存从 merged 改回 active，
            # 侧栏徽标与后续 ship 才跟着恢复。
            if status.status != session.get("worktree_status"):
                self.store.set_worktree(session_id, worktree_status=status.status)
            return WorktreeStatusOut(
                session_id=session_id,
                branch=status.branch,
                base_ref=status.base_ref,
                worktree=status.worktree,
                status=status.status,
                dirty=status.dirty,
                commits_ahead=status.commits_ahead,
                target=status.target,
                files=[WorktreeFileOut(**f) for f in status.files],
            )

        @router.post(
            "/sessions/{session_id}/ship",
            response_model=ShipOut,
            summary="发布：合并 main → 推送远端 → 打 tag 并推送",
            responses=ERROR_RESPONSES,
        )
        async def ship_session(request: Request, session_id: str, body: ShipRequest) -> ShipOut:
            return await self._ship_session(session_id, push=body.push, tag=body.tag)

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
            confirm: bool = Query(default=False, description="存在未合并提交时需确认"),
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        ) -> Response:
            del idempotency_key  # M0 忽略幂等键
            session = self.store.get_session(session_id)
            if session is None:
                raise NotFound(f"未知会话：{session_id}")
            if session.get("repo") and session.get("branch"):
                repo = Path(session["repo"])
                # 守卫以 git 现状为准：缓存里的 merged 可能是上一轮 ship 留下的，
                # 之后又提交的改动不能被当成「已合并」悄悄删掉。
                merged = await asyncio.to_thread(
                    self.worktrees.branch_is_merged,
                    repo=repo,
                    branch=session["branch"],
                    base_ref=session.get("base_ref") or "HEAD",
                )
                if not merged and not confirm:
                    raise WorktreeConflict(
                        f"会话的分支 {session['branch']} 还有未合并的提交，"
                        "删除会连带丢弃工作区；确认无保留价值请带 confirm=true 重试。"
                    )
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        self.worktrees.remove, repo=repo, session_id=session_id, force=confirm
                    )
            if not self.store.delete_session(session_id):
                raise NotFound(f"未知会话：{session_id}")
            # 删掉的可能是归档会话：它那一周的目录空了就一起清掉，别留空壳。
            with contextlib.suppress(Exception):
                self.store.prune_empty_folders()
            access = self._access_control()
            if access is not None:
                with contextlib.suppress(Exception):
                    access.purge_scope("session", session_id)
            # 会话没了，磁盘上的附件字节也要清（库里靠外键级联，文件得自己扫）。
            with contextlib.suppress(Exception):
                self.attachments.delete_session(session_id)
            tool_runtime = self._ctx.capabilities.get("tool_runtime")
            if tool_runtime is not None:
                with contextlib.suppress(Exception):
                    tool_runtime.purge_session(session_id)
            return Response(status_code=204)

        @router.post(
            "/sessions/{session_id}/compact",
            summary="手动压缩会话（/compact）",
            responses=ERROR_RESPONSES,
        )
        async def compact_session(request: Request, session_id: str) -> dict[str, Any]:
            del request
            session = self.store.get_session(session_id)
            if session is None:
                raise NotFound(f"未知会话：{session_id}")
            rows = self.store.message_rows(session_id)
            keep = 8
            if len(rows) <= keep:
                raise InvalidRequest("没有可压缩的历史：至少需要超过保留窗口的消息")
            keep_from = max(1, len(rows) - keep)
            while keep_from < len(rows) and rows[keep_from]["role"] != "user":
                keep_from += 1
            if keep_from >= len(rows):
                keep_from = len(rows) - 1
            old_rows = rows[:keep_from]
            if not old_rows:
                raise InvalidRequest("没有可压缩的历史")
            all_history = [Item(**entry) for entry in self.store.history_items(session_id)]
            old_items = all_history[: len(old_rows)]
            # 压缩这一轮不要工具：请求里 tools=[]，提示词也就不能宣传 tool:* 块
            # （同源不变量）。以前两边不一致，压缩模型同样可能被诱导吐文本标记。
            prompt_plan = build_prompt_plan(
                workspace=str(session["workspace"]) if session.get("workspace") else None,
                tools=[],
                instruction_root=self._instruction_root(session),
                approval_mode=resolve_approval_mode(self._ctx.runtime, session_id),
                approval_tools=[],
            )
            meta: dict[str, Any] = {}
            if session.get("workspace"):
                meta["workspace"] = session["workspace"]
            req = CanonicalRequest(
                id=f"{session_id}:manual-compact",
                trace_id=f"{session_id}:manual-compact",
                conversation_id=session_id,
                model=session.get("model") or self._default_model() or "",
                items=[*prompt_plan.context_items, *old_items],
                tools=[],
                stream=False,
                metadata=meta,
                system_blocks=prompt_plan.system_blocks,
            )
            deployment = await self._ctx.runtime.pipeline.route(req)
            req = req.for_deployment(deployment)
            compactor = self._ctx.capabilities.get("context_compactor")
            if compactor is None or not hasattr(compactor, "summarize_items"):
                raise GatewayError(
                    "上下文压缩能力未启用，无法执行 /compact",
                    code="not_implemented",
                    status=501,
                )
            summary = await compactor.summarize_items(req, old_items, deployment)
            if not summary:
                raise InvalidRequest("当前模型未能生成有效压缩摘要")
            cutoff = int(old_rows[-1]["seq"])
            self.store.set_compaction(session_id, summary=summary, through_seq=cutoff)
            return {
                "summary": summary,
                "through_seq": cutoff,
                "dropped_items": len(old_rows),
            }

        @router.post(
            "/sessions/{session_id}/context/reset",
            summary="重置会话上下文（/reset）：模型从零开始，工作区与 worktree 保持不动",
            responses=ERROR_RESPONSES,
        )
        async def reset_context(session_id: str) -> dict[str, Any]:
            """把会话的模型上下文清空，但**不碰工作区**。

            做法与手动 `/compact` 同源：只把 `compacted_through_seq` 推到最新一条
            消息，再写一句极短的说明当 checkpoint。消息、事件、工作区和 worktree
            一个字节都不删——所以界面上仍能看到历史，模型却从零开始。

            为什么需要它：长会话的上下文会被反复压缩 + 退化（复读、只回计划）
            污染到无法恢复，过去的处置只有「新建会话」，而新建会话会开一个新
            worktree，正在改的文件就丢了。这里补的是「换掉上下文、保留现场」。
            """
            session = self.store.get_session(session_id)
            if session is None:
                raise NotFound(f"未知会话：{session_id}")
            # 工作令牌发起的会话不允许重置上下文：reset 只能由人触发（方案 P3）。
            if self.store.session_has_work_token(session_id):
                raise PermissionDenied(
                    "工作令牌绑定的会话不允许重置上下文；请由人在界面或用户会话里操作"
                )
            running = self._running.get(session_id)
            holder = (running or {}).get("task")
            if holder is not None and not holder.done():
                raise Conflict("这一轮还在跑，先停止或等它结束再重置上下文")
            rows = self.store.message_rows(session_id)
            if not rows:
                raise InvalidRequest("会话还没有任何消息，无需重置")
            cutoff = int(rows[-1]["seq"])
            note = (
                "上下文已由用户重置：此前的对话不再提供。工作区文件、git 分支与 worktree "
                "保持重置前的状态，是最新的真相来源；需要什么就重新读文件确认，"
                "不要凭记忆断言之前做过什么。"
            )
            self.store.set_compaction(
                session_id, summary=note, through_seq=cutoff, trigger="reset"
            )
            with contextlib.suppress(Exception):
                self.store.append_state_event(
                    session_id=session_id,
                    type="context.reset",
                    payload={"through_seq": cutoff, "dropped_items": len(rows)},
                )
            state_cap = self._ctx.capabilities.get("agent_state")
            pause = getattr(state_cap, "pause_for_human", None)
            if callable(pause):
                with contextlib.suppress(Exception):
                    pause(session_id)
            LOGGER.info(
                "手动重置上下文：session=%s through_seq=%s dropped=%s",
                session_id,
                cutoff,
                len(rows),
            )
            return {
                "reset": True,
                "through_seq": cutoff,
                "dropped_items": len(rows),
                "note": note,
            }

        # ---------- 收件箱（对齐 DSH inbox：事件 + 投影） ----------

        @router.get(
            "/sessions/{session_id}/inbox",
            response_model=InboxListOut,
            summary="会话收件箱（排队中 + 已领取未落定）",
            responses=ERROR_RESPONSES,
        )
        async def list_inbox(request: Request, session_id: str) -> InboxListOut:
            del request
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            try:
                items = self.inbox.list(session_id)
            except InboxProjectionError as exc:
                # 历史不自洽（越界坐标 / 重复标识）：响亮失败并指出出错的事件 seq。
                raise GatewayError(
                    f"收件箱历史损坏：{exc}", code="inbox_history_broken", status=500
                ) from exc
            return InboxListOut(items=[InboxItemOut(**item) for item in items])

        @router.post(
            "/sessions/{session_id}/inbox",
            response_model=InboxItemOut,
            status_code=201,
            summary="把一条消息排进收件箱（生成中不再 409）",
            responses=ERROR_RESPONSES,
        )
        async def post_inbox(
            request: Request, session_id: str, body: InboxPostRequest
        ) -> InboxItemOut:
            del request
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            text = body.text.strip()
            if not text and not body.items:
                raise InvalidRequest("消息内容不能为空")
            if len(text) > 200_000:
                raise InvalidRequest("消息过长（上限 200000 字符）")
            items = [item.model_dump() for item in body.items] if body.items else None
            if items:
                self._check_attachment_refs(session_id, list(body.items or []))
            item = self.inbox.enqueue(session_id, target=body.target, text=text, items=items)
            # 新入队 = 用户动作：解除暂停并让网关自己派发（不需要前端再点发送）
            self._runner.resume(session_id)
            self._runner.kick(session_id)
            return InboxItemOut(**item)

        @router.delete(
            "/sessions/{session_id}/inbox/{item_id}",
            status_code=204,
            summary="从收件箱移除一条（已领取未落定的不能删）",
            responses=ERROR_RESPONSES,
        )
        async def delete_inbox(request: Request, session_id: str, item_id: str) -> Response:
            del request
            item = self.inbox.get(session_id, item_id)
            if item is None:
                raise NotFound(f"收件箱里没有这一条：{item_id}")
            if item["state"] != "queued":
                raise Conflict(f"这一条已被领取、正在派发，不能移除：{item_id}")
            self.inbox.discard(session_id, item_id)
            return Response(status_code=204)

        @router.post(
            "/sessions/{session_id}/inbox/{item_id}/steer",
            response_model=InboxItemOut,
            summary="把排队的下一轮消息提升为插话（下一个 step 边界生效）",
            responses=ERROR_RESPONSES,
        )
        async def steer_inbox(request: Request, session_id: str, item_id: str) -> InboxItemOut:
            del request
            item = self.inbox.get(session_id, item_id)
            if item is None:
                raise NotFound(f"收件箱里没有这一条：{item_id}")
            if item["state"] != "queued":
                raise Conflict(f"这一条已被领取、正在派发，不能改成插话：{item_id}")
            promoted = self.inbox.promote(session_id, item_id)
            if promoted is None:
                raise NotFound(f"收件箱里没有这一条：{item_id}")
            return InboxItemOut(**promoted)

        # `/inbox/claim` 已移除：DSH 没有「把队列交给客户端自己发」的语义，领取只发生在
        # 服务端的轮次边界（runner）与步骤边界（插话）。老客户端调它会拿到 404。

        @router.get(
            "/sessions/{session_id}/goal",
            summary="当前会话 goal（续轮状态）",
            responses=ERROR_RESPONSES,
        )
        async def get_goal(request: Request, session_id: str) -> dict[str, Any]:
            del request
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            state = self._ctx.capabilities.get("agent_state")
            goal = state.get_goal(session_id) if state is not None else None
            return {
                "goal": goal.model_dump() if goal is not None else None,
                "armed": bool(state.is_armed(session_id)) if state is not None else False,
            }

        @router.get(
            "/sessions/{session_id}/todos",
            response_model=TodosOut,
            summary="当前会话任务树",
            responses=ERROR_RESPONSES,
        )
        async def get_todos(request: Request, session_id: str) -> dict[str, Any]:
            del request
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            state = self._ctx.capabilities.get("agent_state")
            if state is None:
                raise GatewayError(
                    "agent state 插件未启用，无法读取任务树",
                    code="not_implemented",
                    status=501,
                )
            return {"items": [todo.model_dump() for todo in state.list_todos(session_id)]}

        @router.post(
            "/sessions/{session_id}/goal",
            summary="人工控制 goal（create / resume / pause / clear）",
            responses=ERROR_RESPONSES,
        )
        async def goal_action(request: Request, session_id: str, body: GoalActionRequest) -> dict[str, Any]:
            _require_local_origin(request)
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            state = self._ctx.capabilities.get("agent_state")
            if state is None:
                raise GatewayError(
                    "agent state 插件未启用，无法操作 goal",
                    code="not_implemented",
                    status=501,
                )
            if body.action == "create":
                objective = (body.objective or "").strip()
                if not objective:
                    raise InvalidRequest("创建 goal 需要非空的 objective")
                if body.max_goal_rounds is not None and body.max_goal_rounds < 0:
                    raise InvalidRequest("max_goal_rounds 不能为负数（0 = 不设固定轮次上限）")
                try:
                    goal = state.create_goal(
                        session_id,
                        objective=objective,
                        max_rounds=body.max_goal_rounds,
                    )
                except ValueError as exc:
                    raise InvalidRequest(str(exc)) from exc
                self._runner.resume(session_id)
            elif body.action == "resume":
                goal = state.resume_for_human(session_id)
                self._runner.resume(session_id)
            elif body.action == "pause":
                goal = state.pause_for_human(session_id)
            else:
                state.clear_goal(session_id)
                goal = None
            return {
                "goal": goal.model_dump() if goal is not None else None,
                "armed": bool(state.is_armed(session_id)),
            }

        @router.get(
            "/sessions/{session_id}/usage/turns",
            response_model=UsageTurnsOut,
            summary="按轮用量（ADE M4-c：每 turn 的 token 与费用）",
            responses=ERROR_RESPONSES,
        )
        async def get_usage_turns(request: Request, session_id: str) -> UsageTurnsOut:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            items = [TurnUsageOut(**row) for row in self.store.usage_by_turn(session_id)]
            costs = [item.cost_usd for item in items if item.cost_usd is not None]
            totals: dict[str, Any] = {
                "input_tokens": sum(item.input_tokens for item in items),
                "output_tokens": sum(item.output_tokens for item in items),
                "reasoning_tokens": sum(item.reasoning_tokens for item in items),
                "cached_tokens": sum(item.cached_tokens for item in items),
                "cost_usd": sum(costs) if costs else None,
                "currency": getattr(self._ctx.capabilities.get("meter"), "currency", None)
                or "CNY",
                "unpriced_requests": sum(item.unpriced_requests for item in items),
                "turns": len(items),
            }
            return UsageTurnsOut(items=items, totals=totals)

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
            types: str | None = Query(
                default=None,
                description="逗号分隔的事件类型；轨迹只取 turn/step/tool 账本事件",
            ),
        ) -> EventListOut:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            selected = [item.strip() for item in (types or "").split(",") if item.strip()]
            items, next_cursor = self.store.list_events(
                session_id=session_id,
                cursor=cursor,
                limit=limit,
                types=selected or None,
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
            cursor: str | None = Query(default=None, description="旧语义：取该游标之后的消息"),
            before: str | None = Query(default=None, description="取该游标之前（更早）的一页"),
            after_seq: int | None = Query(default=None, ge=0, description="增量：取 seq 更大的消息"),
            limit: int = Query(default=cfg.default_message_limit, ge=1, le=cfg.max_page_size),
        ) -> MessageListOut:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            if after_seq is not None:
                rows = self.store.message_after_seq(session_id, after_seq=after_seq, limit=limit)
                return MessageListOut(items=rows, next_cursor=None)
            items, next_cursor = self.store.list_messages(
                session_id=session_id, cursor=cursor, before=before, limit=limit
            )
            return MessageListOut(items=items, next_cursor=next_cursor)

        @router.get(
            "/sessions/{session_id}/turns",
            response_model=TurnIndexOut,
            summary="整会话的轮次索引（轮次导航用，不依赖消息分页）",
            responses=ERROR_RESPONSES,
        )
        async def list_turns(
            request: Request,
            session_id: str,
            limit: int = Query(default=500, ge=1, le=2000),
        ) -> TurnIndexOut:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            items = self.store.list_turns(session_id=session_id, limit=limit)
            return TurnIndexOut(items=[TurnIndexItemOut(**item) for item in items])

        @router.get(
            "/sessions/{session_id}/turn-files",
            response_model=TurnFilesOut,
            summary="整会话按轮汇总的产出文件（卡片用，不依赖消息分页）",
            responses=ERROR_RESPONSES,
        )
        async def list_turn_files(
            request: Request,
            session_id: str,
            extensions: str | None = Query(
                default=None,
                description="逗号分隔的后缀白名单；缺省用 agent.deliverable_extensions",
            ),
            limit: int = Query(default=500, ge=1, le=2000, description="最多汇总多少轮"),
        ) -> TurnFilesOut:
            del request
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            if extensions is None:
                allowed = list(runtime.config.agent.deliverable_extensions)
            else:
                try:
                    allowed = normalize_extensions(extensions.split(","))
                except ValueError as exc:
                    raise InvalidRequest(str(exc)) from exc
            turn_ids = [
                item["turn_id"]
                for item in self.store.list_turns(session_id=session_id, limit=limit)
            ]
            by_turn = self.store.list_turn_files(
                session_id=session_id, extensions=allowed, turns=turn_ids
            )
            return TurnFilesOut(
                items=[
                    TurnFilesItemOut(
                        turn_id=turn_id,
                        files=[TurnFileOut(**entry) for entry in by_turn.get(turn_id, [])],
                    )
                    for turn_id in turn_ids
                ],
                extensions=allowed,
            )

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
        async def chat_stop(request: Request, body: StopRequest) -> dict[str, Any]:
            """停止某一轮生成：取消承载这一轮的 asyncio 任务。

            客户端断开（点停止后前端也会 abort）只是让响应停止写入，服务端仍会
            把整轮跑完；刷新过页面时前端连 abort 都没有。所以停止必须由服务端
            真正 cancel 掉那次执行，管线会把它记为 cancelled 并落库。

            队列按 DSH 的 keepInbox 处理：省略 `keep_inbox` = 丢弃排队输入（默认），
            `keep_inbox=true` = 保留队列。
            """
            del request
            session_id = (body.session_id or "").strip()
            if not session_id:
                raise InvalidRequest("session_id 不能为空")
            # 对齐 DSH 的 keepInbox：用户主动停止**默认丢弃**排队输入（每条记一条
            # discarded 事件，可追溯）；keep_inbox=true 才保留队列，等下一次用户动作。
            discarding = body.keep_inbox is not True
            discarded = 0
            if discarding:
                self._stop_discards.add(session_id)
                discarded = self.inbox.discard_all(session_id, outcome="canceled")
                # 已经在某一轮手里的领取也一并落定：这一轮收尾时再放回，等于把用户
                # 明确不要的输入塞回队列（DSH：清空队列的取消会落定领取）。
                self.inbox.settle_all_claimed(session_id, reason="stop_discarded")
            else:
                self._stop_discards.discard(session_id)
            running = self._running.get(session_id)
            task = (running or {}).get("task")
            if running is None or task is None or task.done():
                if running is not None:
                    self._running.pop(session_id, None)
                # 没有在跑的轮次：没有谁会再放回，意图用完即弃。
                self._stop_discards.discard(session_id)
                return {
                    "stopped": False,
                    "session_id": session_id,
                    "request_id": (running or {}).get("request_id"),
                    "discarded": discarded,
                    "goal_paused": False,
                }
            request_id = running.get("request_id")
            goal_paused = self._will_pause_goal(session_id, running)
            if request_id:
                self._user_stops.add(str(request_id))
            task.cancel()
            # 停止只取消当前轮；剩下的排队消息等下一次用户动作（keep_inbox=true 时）
            self._runner.pause(session_id)
            if discarding:
                # 意图活到这一轮真正收尾：收尾里的放回会被改成落定，之后清掉意图。
                task.add_done_callback(lambda _task: self._stop_discards.discard(session_id))
            # 多端：其他设备靠这条状态事件把本地流状态收起来
            with contextlib.suppress(Exception):
                self.store.append_state_event(
                    session_id=session_id,
                    type="turn.cancelled",
                    payload={
                        "request_id": request_id,
                        "requested_by": body.requested_by or "device",
                    },
                )
            return {
                "stopped": True,
                "session_id": session_id,
                "request_id": request_id,
                "discarded": discarded,
                "goal_paused": goal_paused,
            }

        @router.get(
            "/sessions/{session_id}/status",
            summary="会话运行状态（是否正在生成、属于哪个请求）",
            responses=ERROR_RESPONSES,
        )
        async def session_status(session_id: str) -> dict[str, Any]:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            return self._status_snapshot(session_id)

        @router.get(
            "/sessions/{session_id}/pulse",
            response_model=SessionPulseOut,
            summary="会话轮询快照（状态 + 待审批/待回答 + goal/todos + 收件箱）",
            responses=ERROR_RESPONSES,
        )
        async def session_pulse(session_id: str) -> SessionPulseOut:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            return self._pulse_snapshot(session_id)

        @router.post(
            "/chat/resume-claim",
            response_model=ResumeClaimOut,
            summary="抢占一次挂起轮的恢复权（同一 call_id 只允许一台设备 resume）",
            responses=ERROR_RESPONSES,
        )
        async def resume_claim(request: Request, body: ResumeClaimRequest) -> ResumeClaimOut:
            """多端下「批准」会各自触发一次 resume；这里做原子占位，避免工具被执行两次。"""
            del request
            session_id = (body.session_id or "").strip()
            if not session_id:
                raise InvalidRequest("session_id 不能为空")
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            call_id = body.call_id.strip()
            if not call_id:
                raise InvalidRequest("call_id 不能为空")
            claimed_by = body.requested_by or "device"
            existing = self._resume_claims.get(call_id)
            if existing is not None:
                raise Conflict(
                    f"这次挂起已由另一台设备恢复（{existing}）",
                    details={"call_id": call_id, "claimed_by": existing},
                )
            self._resume_claims[call_id] = claimed_by
            token = f"{call_id}:{claimed_by}"
            self.store.append_state_event(
                session_id=session_id,
                type="resume.claimed",
                payload={"call_id": call_id, "claimed_by": claimed_by, "turn_id": None},
            )
            return ResumeClaimOut(call_id=call_id, turn_id="", claim_token=token)

        @router.get(
            "/auto-resume",
            response_model=AutoResumeOut,
            summary="重启恢复卡（挂起会话列表与历史报告）",
        )
        async def get_auto_resume(request: Request) -> AutoResumeOut:
            del request
            return AutoResumeOut(**self._auto_resume.snapshot())

        @router.post(
            "/auto-resume/decide",
            response_model=AutoResumeOut,
            summary="重启恢复卡：继续/忽略选中的会话",
            responses=ERROR_RESPONSES,
        )
        async def decide_auto_resume(
            request: Request, body: AutoResumeDecideIn
        ) -> AutoResumeOut:
            del request
            result = await self._auto_resume.decide(
                resume=body.resume,
                dismiss=body.dismiss,
                resume_all=body.resume_all,
                dismiss_all=body.dismiss_all,
            )
            return AutoResumeOut(**result)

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
                context_windows=described.get("context_windows") or {},
                model_caps=described.get("model_caps") or {},
            )

        # ---------- 配置平面 ----------

        @router.get("/settings", summary="当前配置（脱敏，密钥只给名字）")
        async def get_settings(request: Request) -> dict[str, Any]:
            try:
                return runtime.settings().snapshot()
            except SettingsError as exc:
                raise InvalidRequest(str(exc)) from exc

        @router.get(
            "/settings/agent",
            response_model=AgentSettingsOut,
            summary="agent 段（沙箱与 worktree 边界，只读）",
        )
        async def get_agent_settings(request: Request) -> AgentSettingsOut:
            agent = runtime.config.agent
            return AgentSettingsOut(
                allowed_roots=list(agent.allowed_roots),
                default_workspace=agent.default_workspace,
                worktrees_root=agent.worktrees_root,
                git_mirror=agent.git_mirror,
                max_turn_input_tokens=agent.max_turn_input_tokens,
                max_turn_cost=agent.max_turn_cost,
                max_turn_rounds=agent.max_turn_rounds,
                detached_max_turn_input_tokens=agent.detached_max_turn_input_tokens,
                detached_max_turn_cost=agent.detached_max_turn_cost,
                auto_resume=agent.auto_resume,
                auto_resume_max_age_s=agent.auto_resume_max_age_s,
                auto_resume_unsettled=agent.auto_resume_unsettled,
                auto_resume_settle_ms=agent.auto_resume_settle_ms,
                auto_resume_concurrency=agent.auto_resume_concurrency,
                auto_resume_selection_limit=agent.auto_resume_selection_limit,
                command_timeout_s=agent.command_timeout_s,
                max_output_chars=agent.max_output_chars,
                subagent_model=agent.subagent_model,
                allow_bash_sandbox=agent.allow_bash_sandbox,
                bash_sandbox=agent.bash_sandbox,
                sandbox_network=agent.sandbox_network,
                zgraph_tool_bin=agent.zgraph_tool_bin,
                skills_dirs=list(agent.skills_dirs),
                graph_paths=list(agent.graph_paths),
                approval_mode=agent.approval_mode,
                auto_approve=list(agent.auto_approve),
                allow_project_relax=agent.allow_project_relax,
                deliverable_extensions=list(agent.deliverable_extensions),
            )

        @router.put(
            "/settings/agent",
            response_model=SettingsWriteOut,
            summary="写入 agent 段（沙箱与 worktree 边界）并让相关插件重新读取",
            responses=ERROR_RESPONSES,
        )
        async def put_agent_settings(request: Request, body: AgentUpdate) -> SettingsWriteOut:
            _require_local_origin(request)
            return await _write_settings(runtime, lambda writer: writer.write_agent(body.agent))

        def _web_state() -> WebSettingsOut:
            """读 plugins.tools.web.config（缺省补默认值）+ 生效后端判定。"""
            agent_cfg = runtime.config
            entry = (agent_cfg.plugins or {}).get("tools.web")
            raw = dict(getattr(entry, "config", None) or {}) if entry is not None else {}
            defaults: dict[str, Any] = {
                "search_provider": "auto",
                "searxng_url": "",
                "deepseek_base_url": "",
                "max_results": 8,
                "max_queries": 10,
                "timeout_s": 15.0,
                "max_fetch_bytes": 2_000_000,
                "max_fetch_chars": 100_000,
                "max_redirects": 5,
                "allow_private_hosts": False,
            }
            config = {**defaults, **raw}
            store = getattr(runtime, "secrets", None)
            names = {
                "tavily": "tavily_api_key",
                "deepseek": "deepseek_api_key",
                "brave": "brave_api_key",
                "serper": "serper_api_key",
            }
            configured: dict[str, bool] = {}
            for provider, secret in names.items():
                value = None
                for candidate in (secret, secret.upper()):
                    if store is not None:
                        with contextlib.suppress(Exception):
                            value = value or store.get(candidate)
                    value = value or os.environ.get(candidate, "").strip() or value
                configured[provider] = bool(value)
            provider = str(config.get("search_provider") or "auto")
            if provider == "auto":
                if str(config.get("searxng_url") or "").strip():
                    provider = "searxng"
                elif configured["tavily"]:
                    provider = "tavily"
                elif configured["deepseek"]:
                    provider = "deepseek"
                elif configured["brave"]:
                    provider = "brave"
                elif configured["serper"]:
                    provider = "serper"
                else:
                    provider = "duckduckgo"
            return WebSettingsOut(
                config=config,
                effective_provider=provider,
                key_configured=configured,
                secret_names=names,
            )

        @router.get(
            "/settings/web",
            response_model=WebSettingsOut,
            summary="Web 搜索/抓取配置与当前生效后端",
        )
        async def get_web_settings(request: Request) -> WebSettingsOut:
            return _web_state()

        @router.put(
            "/settings/web",
            response_model=SettingsWriteOut,
            summary="写入 plugins.tools.web.config 并重载 tools.web",
            responses=ERROR_RESPONSES,
        )
        async def put_web_settings(request: Request, body: WebSettingsUpdate) -> SettingsWriteOut:
            _require_local_origin(request)
            return await _write_settings(runtime, lambda writer: writer.write_web(body.web))

        @router.get(
            "/settings/raw",
            response_model=SettingsRawOut,
            summary="配置文件原文（脱敏，只读）",
            responses=ERROR_RESPONSES,
        )
        async def get_settings_raw(
            request: Request,
            file: str = Query(default="config", description="config / models / budgets"),
        ) -> SettingsRawOut:
            # 原文比快照敏感（注释里可能有账号、端点），所以读也要过同源校验。
            _require_local_origin(request)
            try:
                return SettingsRawOut(**runtime.settings().raw(file))
            except SettingsError as exc:
                raise InvalidRequest(str(exc)) from exc

        @router.put(
            "/settings/vendors",
            response_model=SettingsWriteOut,
            summary="替换厂商表",
            responses=ERROR_RESPONSES,
        )
        async def put_vendors(request: Request, body: VendorsUpdate) -> SettingsWriteOut:
            _require_local_origin(request)
            return await _write_settings(runtime, lambda w: w.write_vendors(body.vendors))

        @router.put(
            "/settings/models",
            response_model=SettingsWriteOut,
            summary="替换模型别名与路由",
            responses=ERROR_RESPONSES,
        )
        async def put_models(request: Request, body: ModelsUpdate) -> SettingsWriteOut:
            _require_local_origin(request)
            return await _write_settings(
                runtime,
                lambda w: w.write_models(
                    body.models, body.routing, body.context_windows, body.model_caps
                ),
            )

        @router.put(
            "/settings/secrets/{name}",
            response_model=SettingsWriteOut,
            summary="写入一个密钥（值不回显）",
            responses=ERROR_RESPONSES,
        )
        async def put_secret(request: Request, name: str, body: SecretUpdate) -> SettingsWriteOut:
            _require_local_origin(request)
            return await _write_settings(runtime, lambda w: w.write_secret(name, body.value))

        @router.delete(
            "/settings/secrets/{name}",
            response_model=SettingsWriteOut,
            summary="删除一个密钥",
            responses=ERROR_RESPONSES,
        )
        async def delete_secret(request: Request, name: str) -> SettingsWriteOut:
            _require_local_origin(request)
            return await _write_settings(runtime, lambda w: w.delete_secret(name))

        @router.post("/settings/apply", summary="让磁盘上的配置重新生效")
        async def apply_settings(request: Request) -> dict[str, Any]:
            _require_local_origin(request)
            return await runtime.apply_settings()

        @router.get("/tools", response_model=ToolListOut, summary="已注册的工具")
        async def list_tools(
            request: Request,
            session_id: str | None = Query(default=None, description="按会话过滤"),
        ) -> ToolListOut:
            del request
            runtime = self._tool_runtime()
            specs = runtime.list_tools(session_id)
            return ToolListOut(
                items=[
                    ToolOut(
                        name=spec.name,
                        description=spec.description,
                        parameters=spec.parameters,
                        requires_approval=spec.requires_approval,
                        provider=spec.provider,
                    )
                    for spec in specs
                ]
            )

        @router.get(
            "/tool-approvals",
            response_model=ApprovalListOut,
            summary="全局工具审批记录（跨会话，用于待审批提示）",
            responses=ERROR_RESPONSES,
        )
        async def list_all_approvals(
            request: Request, status: str | None = Query(default=None)
        ) -> ApprovalListOut:
            del request
            runtime = self._tool_runtime()
            # 已删除会话的审批记录会残留在 tool_runtime DB；全局提示不能指向不存在的会话
            records = [
                record
                for record in runtime.list_all_approvals(status=status)
                if self.store.get_session(record.session_id) is not None
            ]
            return ApprovalListOut(items=[_approval_out(a) for a in records])

        @router.get(
            "/sessions/{session_id}/tool-approvals",
            response_model=ApprovalListOut,
            summary="工具审批记录",
            responses=ERROR_RESPONSES,
        )
        async def list_approvals(
            request: Request,
            session_id: str,
            status: str | None = Query(default=None, description="按状态过滤，如 pending"),
        ) -> ApprovalListOut:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            runtime = self._tool_runtime()
            records = runtime.list_approvals(session_id=session_id, status=status)
            return ApprovalListOut(items=[_approval_out(a) for a in records])

        @router.get(
            "/human-inputs",
            response_model=HumanInputListOut,
            summary="全局待回答的问题（跨会话，用于提问提示）",
            responses=ERROR_RESPONSES,
        )
        async def list_all_human_inputs(
            request: Request, status: str | None = Query(default=None)
        ) -> HumanInputListOut:
            del request
            runtime = self._tool_runtime()
            records = [
                record
                for record in runtime.list_all_human_inputs(status=status)
                if self.store.get_session(record.session_id) is not None
            ]
            return HumanInputListOut(items=[_human_input_out(a) for a in records])

        @router.get(
            "/pending",
            response_model=PendingOut,
            summary="跨会话待处理项（待审批 + 待回答，带会话标题）",
            responses=ERROR_RESPONSES,
        )
        async def list_pending(request: Request) -> PendingOut:
            """一次拿齐所有会话的待处理项，只保留仍存在的会话。"""
            del request
            runtime = self._ctx.capabilities.get(TOOL_RUNTIME_CAPABILITY)
            if runtime is None:
                return PendingOut()

            def _session_title(session_id: str) -> str | None:
                session = self.store.get_session(session_id)
                if session is None:
                    return None
                return str(session.get("title") or "")

            approvals: list[PendingApprovalOut] = []
            for record in runtime.list_all_approvals(status="pending"):
                title = _session_title(record.session_id)
                if title is None:
                    continue
                approvals.append(
                    PendingApprovalOut(
                        **_approval_out(record).model_dump(), session_title=title
                    )
                )
            questions: list[PendingHumanInputOut] = []
            for record in runtime.list_all_human_inputs(status="pending"):
                title = _session_title(record.session_id)
                if title is None:
                    continue
                questions.append(
                    PendingHumanInputOut(
                        **_human_input_out(record).model_dump(), session_title=title
                    )
                )
            return PendingOut(approvals=approvals, questions=questions)

        @router.get(
            "/sessions/{session_id}/human-inputs",
            response_model=HumanInputListOut,
            summary="待用户回答的问题",
            responses=ERROR_RESPONSES,
        )
        async def list_human_inputs(
            request: Request,
            session_id: str,
            status: str | None = Query(default=None, description="按状态过滤，如 pending"),
        ) -> HumanInputListOut:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            runtime = self._tool_runtime()
            records = runtime.list_human_inputs(session_id=session_id, status=status)
            return HumanInputListOut(items=[_human_input_out(a) for a in records])

        @router.post(
            "/sessions/{session_id}/human-inputs/{input_id}/answer",
            response_model=HumanInputOut,
            summary="回答一条提问（选项文本或自由文本）",
            responses=ERROR_RESPONSES,
        )
        async def answer_human_input(
            request: Request, session_id: str, input_id: str, body: HumanInputAnswerIn
        ) -> HumanInputOut:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            runtime = self._tool_runtime()
            answer = body.answer.strip()
            if not answer:
                raise InvalidRequest("答案不能为空")
            record = runtime.answer_human_input(input_id, session_id=session_id, answer=answer)
            return _human_input_out(record)

        @router.post(
            "/sessions/{session_id}/tool-approvals/{call_id}",
            response_model=ApprovalOut,
            summary="批准 / 拒绝一次工具调用",
            responses=ERROR_RESPONSES,
        )
        async def decide_approval(
            request: Request, session_id: str, call_id: str, body: ApprovalRequest
        ) -> ApprovalOut:
            if self.store.get_session(session_id) is None:
                raise NotFound(f"未知会话：{session_id}")
            runtime = self._tool_runtime()
            return _approval_out(
                runtime.decide_approval(call_id, session_id=session_id, decision=body.decision)
            )

        @router.get(
            "/usage", response_model=UsageOut, summary="用量汇总", responses=ERROR_RESPONSES
        )
        async def usage(
            request: Request,
            since: str | None = Query(default=None, description="起始时间（ISO8601）"),
            until: str | None = Query(default=None, description="结束时间（ISO8601）"),
            group_by: str = Query(default="model", description="分组维度"),
        ) -> UsageOut:
            summary = await self._usage_summary(since=since, until=until, group_by=group_by)
            return UsageOut(items=summary.get("items") or [], totals=summary.get("totals") or {})

        register_graph_routes(router, runtime=runtime)
        register_mcp_routes(router, runtime=runtime, require_local_origin=_require_local_origin)
        register_pricing_routes(
            router, runtime=runtime, require_local_origin=_require_local_origin
        )
        return router

    # ---------- 对话流 ----------

    def _tool_runtime(self) -> Any:
        runtime = self._ctx.capabilities.get(TOOL_RUNTIME_CAPABILITY)
        if runtime is None:
            raise GatewayError(
                "工具运行时未启用（tool.runtime 插件未启动）", code="not_implemented", status=501
            )
        return runtime

    def _access_control(self) -> Any:
        """工作令牌鉴权能力；未装插件时返回 None（保持旧行为）。"""
        return self._ctx.capabilities.get("access_control")

    def _close_dangling(self, session_id: str, items: list[Item]) -> list[Item]:
        """把历史里没拿到结果的工具调用收口成「已取消」。

        用户没管审批就发了新消息时必须这么做：模型侧不接受「有 tool_calls 却没有
        tool 结果」的历史，厂商会直接 400，整段会话就废了。

        收口同时关掉背后的等待：审批记录置 `expired`，提问记录同样作废（否则界面
        会一直挂着一条其实已经取消的提问，用户还能答它并触发一次空的恢复）。
        """
        closed, dangling = close_dangling_calls(
            items,
            reason=DANGLING_REASON,
            code="APPROVAL_CANCELLED",
            outcome_for=dangling_outcome,
        )
        if not dangling:
            return closed
        runtime = self._ctx.capabilities.get(TOOL_RUNTIME_CAPABILITY)
        for extra in closed[len(items) :]:
            self.store.add_item(
                session_id=session_id,
                item_type=str(extra.type),
                role="tool",
                content=[part.model_dump() for part in extra.content],
                meta={
                    "call_id": extra.call_id,
                    "name": extra.name,
                    "arguments": extra.arguments,
                    "vendor": extra.vendor,
                },
            )
        for call in dangling:
            if runtime is not None:
                runtime.close_approval(call.call_id, session_id=session_id)
        return closed

    def _resolve_overrides(self, overrides: RequestOverrides | None) -> _ResolvedOverrides:
        """请求级配置与凭证 → 管线认的形状。

        凭证在这里解析成明文并包进 SecretStr：之后只有适配器能取到，
        事件流、请求留痕与错误信息拿到的都是星号。
        """
        if overrides is None:
            return _ResolvedOverrides(None, {}, None, {})
        provider = (overrides.provider or "").strip()
        model = (overrides.model or "").strip()
        base_url = (overrides.base_url or "").strip() or None

        deployment: Deployment | None = None
        if provider and model:
            deployment = Deployment(provider=provider, model=model, base_url=base_url)
        elif provider or model or base_url:
            raise InvalidRequest("请求级部署覆盖要同时给出 provider 与 model（base_url 可选）")

        timeout_s = overrides.timeout_s
        if timeout_s is not None and not 0 < timeout_s <= _MAX_REQUEST_TIMEOUT_S:
            raise InvalidRequest(
                f"请求级超时要落在 (0, {_MAX_REQUEST_TIMEOUT_S:g}] 秒之间，收到 {timeout_s}"
            )

        store = self._ctx.runtime.secrets
        credentials: dict[str, SecretStr] = {}
        for vendor, reference in overrides.credentials.items():
            name = (vendor or "").strip()
            if not name:
                raise InvalidRequest("凭证的厂商名不能为空")
            match = _SECRET_REF_RE.fullmatch((reference or "").strip())
            if match is None:
                raise InvalidRequest(f"厂商 {name} 的凭证只能写 ${{secret:NAME}} 引用，不能写明文")
            secret_name = match.group(1)
            value = store.get(secret_name)
            if not value:
                raise InvalidRequest(f"密钥 {secret_name} 未配置，先在设置页写入")
            credentials[name] = SecretStr(value)
        return _ResolvedOverrides(deployment, credentials, timeout_s, dict(overrides.vendor))

    # ---------- 会话同步流（对齐 docs/session-sync-plan.md §6） ----------

    def _notify_session(self, session_id: str) -> None:
        """写入后叫醒该会话的所有订阅者（同步调用，只 set，不 await）。"""
        for waiter in self._waiters.get(session_id, ()):  # pragma: no branch
            waiter.set()

    def _register_waiter(self, session_id: str) -> asyncio.Event:
        waiter = asyncio.Event()
        self._waiters.setdefault(session_id, set()).add(waiter)
        return waiter

    def _unregister_waiter(self, session_id: str, waiter: asyncio.Event) -> None:
        events = self._waiters.get(session_id)
        if events is None:
            return
        events.discard(waiter)
        if not events:
            self._waiters.pop(session_id, None)

    def _sync_payload(self, row: dict[str, Any]) -> dict[str, Any]:
        """把库里的事件还原成客户端帧载荷。

        正文/工具字段名在两条通道上必须完全一致，所以状态事件原样透传，其余
        走现成的 `client_frame(ev, context)`——别在这里手写第二套映射。
        """
        if row["type"] in SYNC_RAW_TYPES:
            return dict(row["payload"])
        # 编码器是插件，client_frame 是模块级纯函数：从它所在的模块取，保证两条
        # 通道的字段名永远一致（别在这里手写第二套映射）。
        encoder = self._ctx.capabilities.require("stream_encoder")
        client_frame = getattr(encoder, "client_frame", None) or (lambda ev, ctx: (
            ev.type.replace("_", "."),
            ev.model_dump(exclude_none=True),
        ))
        context: dict[str, Any] = {"session_id": row["session_id"]}
        turn_context = self.store.turn_context(row["session_id"], row["turn_id"] or "")
        if turn_context:
            context.update(
                {
                    "message_id": turn_context.get("message_id"),
                    "generation_id": turn_context.get("turn_id"),
                    "alias": turn_context.get("alias"),
                }
            )
        try:
            event = StreamEvent(**row["payload"])
        except ValidationError:
            return dict(row["payload"])
        _name, data = client_frame(event, context)
        return data

    def _session_busy(self, session_id: str) -> bool:
        """这一会话是否已有轮次在跑（前台 SSE 或后台 runner 都算）。"""
        entry = self._running.get(session_id)
        task = (entry or {}).get("task")
        return bool(entry and task is not None and not task.done())

    def _rewind_turn(self, *, session_id: str, turn_id: str, reason: str) -> None:
        """回溯到 `turn_id` 之前：作废这一轮并让派生历史立刻生效。

        只允许回溯**最后一轮**（按 messages 的 seq），且必须没有正在跑的生成、
        没有挂起的审批/提问：否则用户是在跟一个还会继续写历史的轮次抢方向盘。
        旧事件留在日志里供审计，派生时按 `turn.rewound` 跳过。
        """
        if self._session_busy(session_id):
            raise Conflict("会话正在生成，结束或停止后再试")
        runtime = self._ctx.capabilities.get(TOOL_RUNTIME_CAPABILITY)
        if runtime is not None:
            pending_approvals = runtime.list_approvals(session_id=session_id, status="pending")
            pending_questions = runtime.list_human_inputs(session_id=session_id, status="pending")
            if pending_approvals or pending_questions:
                raise Conflict("会话还有待处理的审批或提问，先处理完再回溯重试")
        _, last_turn = self.store.message_stats(session_id)
        if last_turn != turn_id:
            # 网络重试原样重放同一次回溯：第一次已经把这一轮作废了，no-op。
            if self.store.turn_was_rewound(session_id, turn_id):
                return
            raise Conflict(
                f"只能回溯最后一轮（当前最后一轮：{last_turn or '无'}）"
            )
        self.store.append_state_event(
            session_id=session_id,
            type="turn.rewound",
            payload={"turn_id": turn_id, "reason": reason},
        )
        # 立刻重建：后续的 _prepare_turn 读的是 messages，旧轮必须已经消失。
        self.store.rebuild_messages(session_id)

    def _status_snapshot(self, session_id: str) -> dict[str, Any]:
        """会话运行状态（`/status` 与 `/pulse.status` 共用同一份形状）。"""
        running = self._running.get(session_id)
        task = (running or {}).get("task")
        active = running is not None and task is not None and not task.done()
        if not active:
            self._running.pop(session_id, None)
        run = (running or {}).get("run") if active else None
        generation_id = run.generation_id if run is not None else None
        # 消息计数与最后一轮 id：后台跑的轮次可能在两次轮询之间就结束，
        # 前端靠这两个值判断「有新内容」，避免界面停在旧消息上。
        count, last_turn = self.store.message_stats(session_id)
        return {
            "session_id": session_id,
            "running": active,
            "request_id": (running or {}).get("request_id") if active else None,
            "running_generation_id": generation_id,
            # 无人附着（页面挂起/断网）：生成仍在跑，前端恢复时按轮重放。
            "detached": bool(run.detached) if run is not None else False,
            # 这一轮在同步流里的起点：恢复时从它前一条开始订阅，整轮重放。
            "running_turn_start_seq": (
                self.store.turn_start_stream_seq(session_id, generation_id)
                if generation_id
                else None
            ),
            "progress": dict(run.progress) if run is not None else None,
            "message_count": count,
            "last_turn_id": last_turn,
            # 同步通道的起点：首次订阅用它跳过历史（历史由消息接口补齐）
            "latest_stream_seq": self.store.latest_stream_seq(session_id),
        }

    def _pulse_snapshot(self, session_id: str) -> SessionPulseOut:
        """一次拿齐前端轮询要的状态；缺哪个插件就退化成该段的空值。"""
        runtime = self._ctx.capabilities.get(TOOL_RUNTIME_CAPABILITY)
        if runtime is not None:
            approvals = [
                _approval_out(record)
                for record in runtime.list_approvals(session_id=session_id, status="pending")
            ]
            questions = [
                _human_input_out(record)
                for record in runtime.list_human_inputs(session_id=session_id, status="pending")
            ]
        else:
            approvals = []
            questions = []

        state = self._ctx.capabilities.get("agent_state")
        if state is not None:
            goal = state.get_goal(session_id)
            goal_state = GoalStateOut(
                goal=goal.model_dump() if goal is not None else None,
                armed=bool(state.is_armed(session_id)),
            )
            todos = [TodoOut(**todo.model_dump()) for todo in state.list_todos(session_id)]
        else:
            goal_state = GoalStateOut()
            todos = []

        try:
            inbox = [InboxItemOut(**item) for item in self.inbox.list(session_id)]
        except InboxProjectionError as exc:
            # 与 /inbox 一致：历史不自洽就响亮失败，不假装队列是空的。
            raise GatewayError(
                f"收件箱历史损坏：{exc}", code="inbox_history_broken", status=500
            ) from exc

        health: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            health = self.store.context_health(session_id)
        return SessionPulseOut(
            status=self._status_snapshot(session_id),
            approvals=approvals,
            questions=questions,
            goal=goal_state,
            todos=todos,
            inbox=inbox,
            context_health=health,
        )

    async def _run_inbox_turn(self, session_id: str, claim: InboxClaimBatch) -> None:
        """后台跑一轮（收件箱派发）：与 HTTP 入口共用 _prepare_turn 与事件落库。

        领取的落定/放回（对齐 DSH）：
        - `_prepare_turn` 之前失败 → 用户消息还没落库，整批**放回** next-turn 队首；
        - `_prepare_turn` 成功 → 用户消息已进历史，领取**落定**（放回会重复发送）。
        """
        runtime = self._ctx.runtime
        request_id = new_request_id()
        session = self.store.get_session(session_id)
        if session is None:
            self._release_inbox_claim(session_id, claim.claim_id, "session_missing")
            return
        entry = claim.entries[0]
        queued_items: list[Item] = []
        for raw in entry.items or []:
            with contextlib.suppress(Exception):
                # 老行（迁移 012 之前）或坏数据：退回纯文本，别让整轮派发失败。
                queued_items.append(Item(**raw))
        body = ChatRequest(
            session_id=session_id,
            items=queued_items
            or [
                Item(
                    type="message",
                    role="user",
                    content=[ContentPart(type="text", text=entry.text)],
                )
            ],
        )
        try:
            (
                session,
                session_id,
                generation_id,
                request_id,
                req,
                rc,
                context,
            ) = await self._prepare_turn(
                session=session,
                session_id=session_id,
                body=body,
                request_id=request_id,
                client="runner",
                path="/api/v1/sessions/{session_id}/inbox",
            )
        except BaseException:
            self._release_inbox_claim(session_id, claim.claim_id, "prepare_failed")
            raise
        self.inbox.settle(
            session_id, claim.claim_id, reason="turn_started", turn_id=generation_id
        )
        task = asyncio.current_task()
        self._running[session_id] = {"request_id": request_id, "task": task}
        try:
            # 整轮生成期间持有写租约：期间任何第二个写者都会被拒绝（判据 13）。
            with self._writer_lease(session_id):
                events = runtime.stream_chat(req, rc)
                recorded = self._record_events(
                    events,
                    session_id=session_id,
                    turn_id=generation_id,
                    context=context,
                    request_id=request_id,
                )
                async for _chunk in recorded:
                    pass
        finally:
            running = self._running.get(session_id)
            if running is not None and running.get("request_id") == request_id:
                self._running.pop(session_id, None)

    def _check_attachment_refs(self, session_id: str, items: list[Item]) -> None:
        """校验请求里的附件引用都属于这个会话（跨会话引用直接拒绝）。

        比「悄悄当占位文字」好：用户看到的是明确的 400，而不是模型说它看不见图。
        """
        for item in items:
            for part in item.content:
                reference = (part.vendor or {}).get("attachment_id")
                if not reference:
                    continue
                if self.attachments.get(session_id, str(reference)) is None:
                    raise InvalidRequest(f"未知附件或不属于本会话：{reference}")

    def _first_attachment_name(self, session_id: str, item: Item) -> str:
        for part in item.content:
            reference = (part.vendor or {}).get("attachment_id")
            if not reference:
                continue
            row = self.attachments.get(session_id, str(reference))
            if row is not None and row["filename"]:
                return str(row["filename"])
        return ""

    @staticmethod
    def _looks_like_long_task(text: str) -> bool:
        """粗判用户这句话是不是「多轮长任务」，用于自动建 goal。"""
        lowered = (text or "").lower()
        markers = (
            "全部一次",
            "一次做完",
            "全部做完",
            "把所有",
            "所有阶段",
            "接着做",
            "继续做",
            "继续开发",
            "做完",
            "完成所有",
            "直到完成",
            "finish all",
            "do all",
            "continue until",
            "keep going",
        )
        return any(marker in lowered for marker in markers)

    def _auto_arm_goal(self, session_id: str, text: str, *, client: str) -> None:
        """用户直接发起的长任务/带 pending todo 的轮次，自动建 goal 并 arm。

        这不是「替模型判断任务完成」，而是补 DSH 的 goal adoption：
        模型经常忘记调 create_goal，用户也没有 /goal 入口；只要 todo 里还有
        多个未完成项，或指令明显是长任务，就先建立一个有轮次预算的 goal，
        后续由 goal round driver 在 turn 结束后续行。
        """
        if client == "runner" or text.startswith("<goal_round>"):
            return
        session = self.store.get_session(session_id) if self.store else None
        if session and session.get("graph_model_id"):
            # 图会话由图控制器拥有 turn，不插 goal round。
            return
        agent = getattr(self._ctx.runtime.config, "agent", None)
        if agent is None or not bool(getattr(agent, "auto_goal", True)):
            return
        state = self._ctx.capabilities.get("agent_state")
        if state is None:
            return
        try:
            todos = list(state.list_todos(session_id))
        except Exception as exc:  # noqa: BLE001 - 读 todo 失败不该打断用户请求
            LOGGER.warning("自动建 goal 读取 todo 失败（%s）：%s", session_id, exc)
            return
        pending = [
            todo
            for todo in todos
            if str(getattr(todo, "status", "")) in ("pending", "in_progress")
        ]
        threshold = max(1, int(getattr(agent, "auto_goal_min_pending_todos", 2) or 2))
        if len(pending) < threshold and not self._looks_like_long_task(text):
            return
        try:
            goal = state.get_goal(session_id)
        except Exception:
            goal = None
        if goal is not None:
            is_armed = getattr(state, "is_armed", None)
            armed = bool(is_armed(session_id)) if callable(is_armed) else False
            if goal.phase == "active":
                if not armed:
                    rearm = getattr(state, "rearm_active", None)
                    if callable(rearm):
                        with contextlib.suppress(Exception):
                            rearm(session_id)
                return
            if goal.phase != "complete":
                # paused / blocked 是用户或系统明确停的：不抢着复活。
                return
            # complete：旧目标已经做完，但 todo 里还有未完成项（或这次又是长任务）。
            # 以前这里无条件 return，等于「一个会话一辈子只可能有一个自动 goal」——
            # 线上真实案例：goal 在 00:09 标 complete 之后，同一会话里再来的长任务
            # （项目级可访问目录）永远得不到续行，模型停在半句就再没人推它。
        objective_parts = [
            str(getattr(todo, "content", "")).strip() for todo in pending[:8]
        ]
        objective = text.strip()
        # 目标必须先是用户原话：没有用户原话就不自动建 goal——拿模型自己登记的
        # 待办当目标，会让它对着自己的话反复自证（线上 sess_a5cb4b6ad9974fd9）。
        if not objective:
            return
        if objective_parts:
            tail = "；".join(part for part in objective_parts if part)
            # 待办是「模型自己登记的进度草稿」，不是用户需求：线上真实事故
            # （sess_a5cb4b6ad9974fd9「新需求」）里，一条模型自己写的
            # 「复位 R-14 保持断点」被拼进 goal objective，压缩之后被当成既定
            # 事实反复自证。保留它帮模型对抗压缩失忆，但必须标明来源与权威性
            # （对齐 DSH：goal objective 只来自 direct human request）。
            note = "模型自登记、未经用户确认，可能过时或本身有误；冲突时以用户原始需求为准"
            objective = f"{objective}\n\n待办（{note}）：{tail}"
        objective = objective.strip()[:4000]
        if not objective:
            return
        # 0 合法：不设固定轮次上限，交给单轮预算 / 用户停止兜底。
        max_rounds = max(0, int(getattr(agent, "auto_goal_max_rounds", 0) or 0))
        try:
            created = state.create_goal(
                session_id,
                objective=objective,
                max_rounds=max_rounds,
            )
        except ValueError:
            return
        with contextlib.suppress(Exception):
            self.store.append_state_event(
                session_id=session_id,
                type="goal.updated",
                payload={"goal": created.model_dump(), "armed": True, "source": "auto"},
            )
        LOGGER.info(
            "自动创建 goal：session=%s pending=%s rounds=%s",
            session_id,
            len(pending),
            max_rounds,
        )

    def _publish_goal_state(self, session_id: str) -> None:
        state = self._ctx.capabilities.get("agent_state")
        if state is None:
            return
        try:
            goal = state.get_goal(session_id)
            armed = bool(state.is_armed(session_id))
        except Exception:
            return
        with contextlib.suppress(Exception):
            self.store.append_state_event(
                session_id=session_id,
                type="goal.updated",
                payload={
                    "goal": goal.model_dump() if goal is not None else None,
                    "armed": armed,
                },
            )

    def _will_pause_goal(self, session_id: str, running: dict[str, Any] | None) -> bool:
        """取消这一轮会不会把 goal 暂停（cancel → pause，对齐 DSH）。

        任何一轮被取消都会：`_maybe_schedule_goal_round` 在 `status == "cancelled"`
        时直接调 `pause_on_cancel`（goal round 另在管线 finally 里调一次）。只要
        goal 还是 active 就会被置成 paused，这里提前算给 /chat/stop，让界面能在
        停止后如实告诉用户「目标已暂停，可恢复」。
        """
        if not running:
            return False
        state = self._ctx.capabilities.get("agent_state")
        if state is None:
            return False
        try:
            goal = state.get_goal(session_id)
        except Exception:  # noqa: BLE001 - 读不到就不承诺
            return False
        return goal is not None and goal.phase == "active"

    def _has_pending_human_work(self, session_id: str) -> bool:
        """会话里是否还有人没处理的审批或提问。

        读失败按「有」处理（fail-closed）：不确定是不是有人在等，就宁可停在原地，
        也不要自动续行把那条等待顶掉。
        """
        runtime = self._ctx.capabilities.get(TOOL_RUNTIME_CAPABILITY)
        if runtime is None:
            return False
        try:
            if runtime.list_approvals(session_id=session_id, status="pending"):
                return True
            return bool(runtime.list_human_inputs(session_id=session_id, status="pending"))
        except Exception as exc:  # noqa: BLE001 - 读不到就按「有人在等」处理
            LOGGER.warning("读取待处理审批/提问失败（%s）：%s", session_id, exc)
            return True

    def _maybe_schedule_goal_round(
        self,
        session_id: str,
        *,
        request_id: str | None,
        status: str,
        finish_reason: str | None,
        suspended: bool = False,
        error_code: str | None = None,
    ) -> None:
        """turn 结束后由网关开下一轮 goal round（对齐 DSH 的 idle/new-turn）。

        这里有五个硬条件：
        - 这一轮不是挂起等人：`suspended=True` 的轮次还开着（判据 9），续行等于
          用新轮次把悬空的审批/提问顶掉——线上「费用计算」会话就此凭空多出一条
          「审批取消」，提问卡也被收口；
        - 会话里没有待处理的审批/提问（含之前遗留的），否则同样是在替用户取消；
        - 这一轮正常 completed，且不是 budget 等止损收尾；
          （例外：`_RECOVERABLE_TURN_FAILURES` 里的失败算「格式问题」，见
          `_schedule_failure_continue`——失败轮停在原地等于让会话静默死掉）
        - goal 是 active + armed，且还有轮次；
        - 没有人类消息排在 next_turn（人类优先），runner 没有被停止按钮暂停。
        """
        if self._stopping or not session_id:
            return
        if suspended:
            return
        running = self._running.get(session_id)
        holder = (running or {}).get("task")
        if (
            running is not None
            and holder is not None
            and not holder.done()
            and running.get("request_id") != request_id
        ):
            # 已经有另一个前台轮在跑（不是刚结束的这一轮）：等它结束。
            return
        session = self.store.get_session(session_id) if self.store else None
        if session and session.get("graph_model_id"):
            return
        state = self._ctx.capabilities.get("agent_state")
        if state is None:
            return
        if status == "cancelled":
            pause = getattr(state, "pause_on_cancel", None)
            if callable(pause):
                with contextlib.suppress(Exception):
                    pause(session_id)
                self._publish_goal_state(session_id)
            return
        if status == "failed" and error_code in _RECOVERABLE_TURN_FAILURES:
            self._schedule_failure_continue(session_id, error_code=str(error_code))
            return
        if status != "completed":
            return
        if self._has_pending_human_work(session_id):
            # 有人在等结论：审批/提问没处理就续行，等于替用户把它取消掉。
            return
        reason = (finish_reason or "").strip()
        if reason in ("budget", "cancelled", "error", "degenerate"):
            # budget：单轮预算到顶，账单已给用户；再排一轮 goal round 等于绕开预算。
            return
        if reason != "dangling":
            # 正常收尾：把「可疑收尾自动续行」的计数清零，下次退化重新给额度。
            self._dangling_continues.pop(session_id, None)
            self._failure_continues.pop(session_id, None)
        if self._runner.paused(session_id):
            return
        try:
            queued = self.inbox.list(session_id)
        except Exception:
            queued = []
        if queued:
            # 人类排队的消息优先；goal 保持 active，等人类这轮结束后再判。
            return
        try:
            plan = state.next_goal_round(session_id, finish_reason=reason or None)
        except Exception as exc:  # noqa: BLE001 - 续行决策失败不该影响落库
            LOGGER.warning("goal round 决策失败（%s）：%s", session_id, exc)
            return
        if not plan and reason == "dangling":
            # 模型只回了一句计划就收尾，又没有 armed goal：用 pending todo 兜一手，
            # 免得会话就这么停到用户下次开口（线上 82 回合那次就是这样停住的）。
            plan = self._continue_after_dangling(session_id, state)
        if not plan:
            return
        if plan.get("action") == "blocked":
            self._publish_goal_state(session_id)
            return
        prompt = str(plan.get("prompt") or "").strip()
        if not prompt:
            return
        try:
            self.inbox.enqueue(
                session_id,
                target="next_turn",
                text=prompt,
            )
        except Exception as exc:  # noqa: BLE001 - 入队失败就停在原地，等用户
            LOGGER.warning("goal round 入队失败（%s）：%s", session_id, exc)
            return
        self._publish_goal_state(session_id)
        LOGGER.info(
            "goal round 入队：session=%s round=%s/%s",
            session_id,
            plan.get("round"),
            plan.get("max_rounds"),
        )
        self._runner.resume(session_id)
        self._runner.kick(session_id)

    @staticmethod
    def _row_text(row: dict[str, Any]) -> str:
        """把一条消息行里的正文拼出来（content 已由 store 解析成 list）。"""
        content = row.get("content") or []
        if isinstance(content, str):
            with contextlib.suppress(ValueError):
                content = json.loads(content)
        if not isinstance(content, list):
            return ""
        return "".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ).strip()

    def _last_user_request(self, session_id: str, *, limit: int = 40) -> str:
        """会话里最近一条用户原话（跳过 `<goal_round>` 这类系统派发的轮次）。"""
        store = getattr(self, "store", None)
        if store is None:
            return ""
        try:
            page, _cursor = store.list_messages(session_id=session_id, limit=limit)
        except Exception:  # noqa: BLE001 - 读不到就当作没有用户原话
            return ""
        for row in reversed(page):
            if str(row.get("role") or "") != "user":
                continue
            text = self._row_text(row)
            if text and not text.startswith("<goal_round>"):
                return text
        return ""

    def _schedule_failure_continue(self, session_id: str, *, error_code: str) -> None:
        """失败轮自动续一次：格式问题/上游瞬时故障不该让会话静默停在原地。

        线上 sess_af504f650fd04a21：17:51 因为「模型把工具调用写成文本标记」判死，
        之后两个小时一条新事件都没有——那一轮改过的文件、跑过的测试都还在，只是
        没人把它再叫起来。这里补一条续行指令（不是 goal round，不消耗 goal 额度），
        同一段空闲最多 2 次；正常收尾时计数清零。
        """
        if self._has_pending_human_work(session_id):
            return
        if self._runner.paused(session_id):
            return
        tries = self._failure_continues.get(session_id, 0)
        if tries >= 2:
            return
        try:
            queued = self.inbox.list(session_id)
        except Exception:  # noqa: BLE001 - 读不到队列就当没有
            queued = []
        if queued:
            # 人类排队的消息优先：别用自动续行把用户的话顶掉。
            return
        prompt = (
            f"[续行] 上一轮没有正常结束（{error_code}）。工作区里的改动、工具结果和待办"
            "都还在，请接着把它们做完：直接调用工具（bash / read / grep / edit / write），"
            "不要把工具调用写进正文；如果确实已经做完，给出明确结论。"
        )
        try:
            self.inbox.enqueue(session_id, target="next_turn", text=prompt)
        except Exception as exc:  # noqa: BLE001 - 入队失败就停在原地等用户
            LOGGER.warning("失败轮续行入队失败（%s）：%s", session_id, exc)
            return
        self._failure_continues[session_id] = tries + 1
        LOGGER.info(
            "失败轮自动续行：session=%s code=%s attempt=%s",
            session_id,
            error_code,
            tries + 1,
        )
        self._runner.resume(session_id)
        self._runner.kick(session_id)

    def _continue_after_dangling(self, session_id: str, state: Any) -> dict[str, Any] | None:
        """「只回计划就收尾」且没有 armed goal 时，用 pending todo 兜一手续一轮。

        只在这几条同时成立时才自动续，避免把「模型想收尾」误当成「还要跑」：

        - 配置允许（`dangling_auto_continue_rounds > 0`）；
        - 没有 armed 的 goal（有的话 goal round driver 自己会续）；
        - todo 里确实还有 pending / in_progress 的活；
        - 同一段空闲里自动续行的次数还没到上限（默认 2 次），防止空转烧钱。

        建出来的 goal 轮次上限就是 `dangling_auto_continue_rounds`（默认 4），
        跑完自动 blocked，不会无限续。
        """
        agent = getattr(self._ctx.runtime.config, "agent", None)
        rounds = max(0, int(getattr(agent, "dangling_auto_continue_rounds", 4) or 0))
        if rounds <= 0:
            return None
        if self._dangling_continues.get(session_id, 0) >= 2:
            return None
        try:
            if state.is_armed(session_id):
                return None
            goal = state.get_goal(session_id)
            todos = list(state.list_todos(session_id))
        except Exception:  # noqa: BLE001 - 状态读不出来就不续
            return None
        if goal is not None and goal.phase != "complete":
            return None
        pending = [
            todo
            for todo in todos
            if str(getattr(todo, "status", "")) in ("pending", "in_progress")
        ]
        request = self._last_user_request(session_id)
        if not request:
            # 没有用户原话就不建目标：不能拿模型自己写的待办当「用户要的」。
            return None
        tail = "；".join(
            str(getattr(todo, "content", "")).strip()
            for todo in pending[:8]
            if str(getattr(todo, "content", "")).strip()
        )
        if not tail:
            return None
        note = "模型自登记、未经用户确认，可能过时或本身有误；冲突时以用户原始需求为准"
        try:
            created = state.create_goal(
                session_id,
                objective=f"{request[:300]}\n\n待办（{note}）：{tail}",
                max_rounds=rounds,
            )
        except Exception as exc:  # noqa: BLE001 - 建不出来就停在这里等用户
            LOGGER.warning("可疑收尾自动续行建 goal 失败（%s）：%s", session_id, exc)
            return None
        self._dangling_continues[session_id] = self._dangling_continues.get(session_id, 0) + 1
        with contextlib.suppress(Exception):
            self.store.append_state_event(
                session_id=session_id,
                type="goal.updated",
                payload={"goal": created.model_dump(), "armed": True, "source": "dangling"},
            )
        LOGGER.info("可疑收尾自动续行：session=%s rounds=%s", session_id, rounds)
        return state.next_goal_round(session_id, finish_reason="dangling")

    def _surface_items(
        self,
        session_id: str,
        surface: dict[str, Any] | None,
        history_seqs: set[int],
    ) -> list[Item]:
        """装配 checkpoint + anchors + pins（§4.2/§4.5）。

        锚点与钉住集按 seq 从 messages 逐字取回；若该 seq 已落在本次 history
        （`> material_through`）里就跳过，避免同一条消息发两遍。
        """
        if surface is None:
            return []
        checkpoint = surface.get("checkpoint") or {}
        items: list[Item] = []
        summary = str(checkpoint.get("summary_md") or "")
        facts = surface.get("facts") or []
        if summary or facts:
            # P2：facts 是结构化真源，确定性渲染在 8 段叙事之前；同一 revision
            # 内逐字节稳定（缓存前提）。
            text = checkpoint_payload(
                summary_md=summary,
                facts=facts,
                facts_enabled=bool(facts),
                preamble=COMPACTION_PREAMBLE,
            )
            items.append(
                Item(
                    type="message",
                    role="user",
                    # checkpoint 是可替换摘要，不是任务描述；打标后压缩器不会把它
                    # 当锚点保留，也不会让两份 checkpoint 互相复读。
                    vendor={"portico.kind": CHECKPOINT_KIND},
                    content=[ContentPart(type="text", text=text)],
                )
            )
        injected = set(history_seqs)
        anchors = surface.get("anchors") or {}
        anchor_seqs: list[int] = []
        for key in ("objective_seq", "last_user_seq"):
            try:
                seq = int(anchors.get(key) or 0)
            except (TypeError, ValueError):
                seq = 0
            if seq > 0 and seq not in injected and seq not in anchor_seqs:
                anchor_seqs.append(seq)
                injected.add(seq)
        for entry in self.store.context_message_items(session_id, anchor_seqs):
            injected.add(int((entry.get("vendor") or {}).get("portico.seq") or 0))
            items.append(Item(**entry))
        pin_seqs: list[int] = []
        for pin in surface.get("pins") or []:
            try:
                seq = int(pin.get("seq") if isinstance(pin, dict) else pin)
            except (TypeError, ValueError):
                continue
            if seq > 0 and seq not in injected and seq not in pin_seqs:
                pin_seqs.append(seq)
        if pin_seqs:
            # 工具调用与结果成对取回：只取结果会被厂商 400。
            for entry in self.store.context_message_items(
                session_id, pin_seqs, include_pairs=True
            ):
                seq = int((entry.get("vendor") or {}).get("portico.seq") or 0)
                if seq and seq in injected:
                    continue
                if seq:
                    injected.add(seq)
                items.append(Item(**entry))
        return items

    async def _prepare_turn(
        self,
        *,
        session: dict[str, Any],
        session_id: str,
        body: ChatRequest,
        request_id: str,
        client: str,
        path: str,
        resuming: bool = False,
        generation_id: str | None = None,
    ) -> tuple[dict[str, Any], str, str, str, CanonicalRequest, RequestContext, dict[str, Any]]:
        """把一次请求准备成管线可以直接跑的 (req, rc)。

        HTTP 入口（SSE）与后台 runner（收件箱派发）共用这一段：历史、压缩、
        用户消息落库、标题、system blocks、durable context、metadata 都在这里。
        """
        resolved = self._resolve_overrides(body.overrides)
        generation_id = generation_id or body.generation_id or f"{session_id}:{request_id}"
        # rpcId 幂等（阶段 3 遗留项 ①）：客户端重试带同一个 request_id 时，不再
        # 重复落库同一条用户消息——以前重发就会多出一条一样的 user 消息，
        # 模型历史里出现两条重复输入。
        #
        # 判重依据是日志（事件日志天然能按 rpcId 查重）；已提交过就沿用原来的
        # turn_id，并把这次请求标成 duplicate，让调用方知道「这是重试」。
        rpc_id = str(body.metadata.get("rpc_id") or "").strip() or None
        duplicate_of: dict[str, Any] | None = None
        if rpc_id:
            existing = self.store.log.find_by_rpc(session_id, rpc_id)
            if existing is not None:
                duplicate_of = {
                    "rpc_id": rpc_id,
                    "turn_id": existing["turn_id"],
                    "accepted": self.store.log.submitted(session_id, rpc_id) or {},
                }
                # 重试不重新落库用户消息，也不改这一轮的标识。
                generation_id = existing["turn_id"]
        # 历史条目（本次请求之前落库的部分）+ 本次条目。
        # 持久 surface（docs/context-management-refactor.html §4.2）：cutoff 之前
        # 不再发送原文，由 checkpoint + anchors + pins 代表；没有 surface 的旧库
        # 由 store 就地回填一条 legacy checkpoint。
        surface = self.store.context_surface(session_id)
        after_seq = int(surface["material_through_seq"]) if surface else None
        history_entries = self.store.history_items(session_id, after_seq=after_seq)
        history = [Item(**entry) for entry in history_entries]
        history_seqs = {
            int((entry.get("vendor") or {}).get("portico.seq") or 0)
            for entry in history_entries
        }
        history_seqs.discard(0)
        surface_items = self._surface_items(session_id, surface, history_seqs)
        parent_id = self.store.last_message_id(session_id)
        # 附件引用先校验：未知 / 别的会话的 id 直接报错，别让它到模型那儿变成占位文字。
        self._check_attachment_refs(session_id, body.items)
        first_user: Item | None = None
        for item in body.items:
            if item.type == "message" and item.role == "user":
                first_user = first_user or item
                if duplicate_of is not None:
                    # 重试：这条消息早就落过库了，跳过写入（幂等）。
                    continue
                message = self.store.add_message(
                    session_id=session_id,
                    role="user",
                    content=[part.model_dump() for part in item.content],
                    parent_id=parent_id,
                    status="completed",
                    turn_id=generation_id,
                    rpc_id=rpc_id,
                )
                parent_id = message["id"]
        if first_user is not None:
            # 用户重新对话 ⇒ 会话移出归档、回到活跃列表（需求：重新对话后不再算归档）。
            # 放在消息落库之后：写失败就不该把会话从归档里放出来。
            with contextlib.suppress(Exception):
                if self.store.unarchive_session(session_id):
                    # 搬走后就地清空目录：那一周没有别的会话了，别留一个空壳到下次归档。
                    self.store.prune_empty_folders()
                    session = self.store.get_session(session_id) or session
                    self._notify_session(session_id)
        if first_user is not None and not session.get("title"):
            text = first_user.text().strip()
            if not text:
                # 只发了附件的会话也要有标题：用第一个附件的文件名。
                text = self._first_attachment_name(session_id, first_user)
            if text:
                self.store.update_session(session_id, title=text[:40])
        if first_user is not None:
            self._auto_arm_goal(session_id, first_user.text().strip(), client=client)

        alias = body.model or session.get("model") or self._default_model()
        model = alias or ""
        self._check_reasoning_effort(model, body.params.reasoning_effort)
        # 同一 rpcId 的重放（幂等）不重新收口：那条历史属于原来那一轮，收口会写重；
        # 而且它还会以原 turn_id 重新生成（见 chat_stream 的 duplicate 短路）。
        items = (
            history
            if resuming or duplicate_of is not None
            else self._close_dangling(session_id, history)
        )
        items.extend(body.items)

        metadata = dict(body.metadata)
        # 用户直接发起的轮次：goal 工具据此放行 create/edit/pause/resume。
        is_goal_round = bool(
            first_user is not None
            and first_user.text().strip().startswith("<goal_round>")
        )
        metadata["human"] = not is_goal_round
        if is_goal_round:
            metadata["goal_round"] = True
        # 工具集由服务端按步骤捕获（对齐 DSH 的 ToolStep）：客户端传什么都不算数。
        # 以前这里用的是 `body.tools`——收件箱派发那条内部路径不传 tools，请求就
        # 变成「提示词宣传 39 个工具、请求里 0 个」，模型只好把调用写成文本标记
        # （线上真实案例见 docs/dsh-alignment-spec.md）。
        request_tools: list[ToolDef] = []
        if resuming:
            metadata["tool_resume"] = True
        # 工具执行的会话上下文：workspace 只认会话记录里的这份，客户端传的不算数
        # （防止模型或前端把路径指到工作区外）。
        metadata.pop("workspace", None)
        if session.get("workspace"):
            metadata["workspace"] = session["workspace"]
        # 工具上下文要按项目解析能力（如 ops.deploy 的 target）：同样只认会话记录。
        metadata.pop("project_id", None)
        if session.get("project_id"):
            metadata["project_id"] = session["project_id"]

        # DSH 式 prompt：system sections + runtime/instructions user context。
        default_blocks: list[SystemBlock] = []
        context_items = []
        if not metadata.get("skip_default_prompt"):
            tool_specs = []
            with contextlib.suppress(Exception):
                tool_specs = list(self._tool_runtime().list_tools(session_id))
            tool_names: list[str] = [spec.name for spec in tool_specs]
            # 提示词与请求工具同源：同一个列表派生出 tool:* 块与 req.tools，
            # 内核的 `_check_tool_consistency` 再兜一道底。
            request_tools = [
                ToolDef(
                    name=spec.name,
                    description=spec.description,
                    parameters=spec.parameters,
                    requires_approval=spec.requires_approval,
                    vendor={**spec.vendor, "provider": spec.provider},
                )
                for spec in tool_specs
            ]
            env_info = None
            provider = getattr(self, "_project_env", None)
            if provider is not None:
                with contextlib.suppress(Exception):
                    env_info = provider.session_env(session_id)
            prompt_plan = build_prompt_plan(
                workspace=str(session["workspace"]) if session.get("workspace") else None,
                tools=tool_names,
                instruction_root=self._instruction_root(session),
                approval_mode=resolve_approval_mode(self._ctx.runtime, session_id),
                approval_tools=[spec.name for spec in tool_specs if spec.requires_approval],
                env=env_info,
            )
            registry = getattr(self._ctx.runtime, "system_prompt", None)
            if registry is not None:
                assembly = registry.assemble(
                    tools=[ToolDef(name=name) for name in (tool_names or [])],
                    context={
                        "provider": None,
                        "model": model,
                        "workspace": session.get("workspace"),
                        # 工具集由上面的 tools 参数给出：assemble 自己按它填
                        # ctx["tools"] / ["tool_names"] / ["tools_known"]，注册表里的
                        # 片段据此过滤与声明宣传。空列表表示「这一轮明确没有工具」，
                        # 与 build_prompt_plan(tools=tool_names) 的口径一致。
                    },
                )
                # 注册表只管它自己注册的 section；`build_prompt_plan` 生成的 per-tool
                # guidance 不能丢——否则模型看不到「用 read 而不是 cat/sed」这类规则。
                default_blocks = list(assembly.sections)
                known = {block.name for block in default_blocks}
                default_blocks.extend(
                    block
                    for block in prompt_plan.system_blocks
                    if block.name.startswith("tool:") and block.name not in known
                )
                default_blocks.sort(key=lambda block: (block.order, block.name))
                if request_tools:
                    request_tools = registry.order_tools(request_tools)
            else:
                default_blocks = prompt_plan.system_blocks
            # Durable context: sync to session_context, then build items from
            # the persisted rows so replay/resume and compaction see the same text.
            if prompt_plan.context_records:
                stored = self.store.sync_context(session_id, prompt_plan.context_records)
                # runtime facts 放 system 段（DSH 式），只有 instructions 继续作为
                # <system-reminder> user 消息；两者都来自 durable session_context。
                runtime_blocks = []
                context_items = []
                for row in stored:
                    if row["kind"] == "runtime":
                        runtime_blocks.append(
                            SystemBlock(
                                name="runtime:context",
                                order=ORDER_RUNTIME_CONTEXT,
                                text=row["text"],
                                source="portico.prompt",
                            )
                        )
                    else:
                        context_items.append(
                            Item(
                                type="message",
                                role="user",
                                content=[ContentPart(type="text", text=row["text"])],
                            )
                        )
                default_blocks = sorted(
                    [*default_blocks, *runtime_blocks], key=lambda b: (b.order, b.name)
                )
            else:
                context_items = prompt_plan.context_items
            state = self._ctx.capabilities.get("agent_state")
            if state is not None:
                render_decisions = getattr(state, "render_decisions", None)
                decision_text = render_decisions(session_id) if callable(render_decisions) else ""
                if decision_text:
                    default_blocks.append(
                        SystemBlock(
                            name="decision:state",
                            order=9050,
                            text=decision_text,
                            source="agent.state",
                        )
                    )
                todo_text = state.render_todos(session_id)
                if todo_text:
                    default_blocks.append(
                        SystemBlock(
                            name="todo:state",
                            order=9100,
                            text=todo_text,
                            source="agent.state",
                        )
                    )
                    default_blocks.sort(key=lambda b: (b.order, b.name))
                goal_text = state.render_goal(session_id)
                if goal_text:
                    default_blocks.append(
                        SystemBlock(
                            name="goal:state",
                            order=9200,
                            text=goal_text,
                            source="agent.state",
                        )
                    )
                    default_blocks.sort(key=lambda b: (b.order, b.name))
        if context_items:
            items = [*context_items, *items]
        if surface_items:
            # 固定顺序 checkpoint → anchors → pins → history，保证同一 revision
            # 的前缀逐字节稳定（缓存前提）。
            items = [*surface_items, *items]
        # 附件引用 → 厂商可读分段（图片转 data URL、文本内联、其它走 file）：
        # 落库时只存引用，真正发给模型前才现读现展开（对齐 DSH 的 attachment）。
        limits = self._attachment_limits()
        # 这里同步展开：一次请求最多几十 MB 的读盘 + base64，单用户网关下是毫秒级；
        # 而会话库的连接是线程绑定的（sqlite3 默认 check_same_thread），丢到线程池里
        # 会直接 ProgrammingError，所以不图这个「异步」。
        items = expand_items(
            items, store=self.attachments, session_id=session_id, limits=limits
        )
        required_caps = set(body.required_caps)
        if any(part.type == "image" for item in items for part in item.content):
            # 有图就必须路由到声明了 vision 的部署，否则上游会 400 得莫名其妙。
            required_caps.add("vision")
        message_id = new_message_id()
        self._pending[request_id] = {
            "session_id": session_id,
            "message_id": message_id,
            "parent_id": parent_id,
            "turn_id": generation_id,
        }
        trace_id = new_trace_id()
        req = CanonicalRequest(
            id=request_id,
            trace_id=trace_id,
            conversation_id=session_id,
            model=model,
            items=items,
            tools=request_tools,
            params=body.params,
            stream=True,
            required_caps=required_caps,
            metadata=metadata,
            system_blocks=default_blocks,
            deployment_override=resolved.deployment,
            credentials=resolved.credentials,
            timeout_s=resolved.timeout_s,
            request_vendor=resolved.vendor,
        )
        rc = RequestContext(
            request_id=request_id,
            trace_id=trace_id,
            client=client,
            endpoint="chat.stream",
            method="POST",
            path=path,
            conversation_id=session_id,
        )

        context = {
            "session_id": session_id,
            "message_id": self._pending[request_id]["message_id"],
            "generation_id": generation_id,
            "alias": alias or None,
            # rpcId 幂等：非空表示这次是重试，调用方不要再落库/重复受理。
            "duplicate_of": duplicate_of,
        }
        return session, session_id, generation_id, request_id, req, rc, context

    async def _chat_stream(self, request: Request, body: ChatRequest) -> Response:
        runtime = self._ctx.runtime
        request_id = getattr(request.state, "portico_request_id", None) or new_request_id()
        encoder = self._ctx.capabilities.require("stream_encoder")

        # 工具集由服务端按步骤捕获（DSH 的 ToolStep）：客户端再声明一遍只会造出
        # 第二个真相来源——线上「提示词宣传 39 个工具、请求 0 个」就是这么来的。
        # 传了直接拒绝（0.1.93 起），但**不按参数错误报**：带 tools 的只有内存里
        # 跑着旧构建的页面，用户能做的只有刷新。线上真实案例见
        # docs 与 src/portico/kernel/protocol.py 的说明。
        if "tools" in body.model_fields_set:
            raise _client_outdated(body, "这个页面还在发送已废弃的 tools 字段（0.1.92 及更早的前端）")
        # 协议版本握手：新客户端会带上 client_protocol；低于下限说明页面太旧，
        # 同样给可照做的提示。没上报的客户端（命令行、旧但兼容）按兼容处理。
        if body.client_protocol is not None and body.client_protocol < MIN_CHAT_PROTOCOL:
            raise _client_outdated(
                body,
                f"这个页面的对话协议版本是 {body.client_protocol}，"
                f"低于服务端要求的 {MIN_CHAT_PROTOCOL}",
            )

        # 带请求级配置与凭证的请求等于「用某把钥匙调某个部署」，跟写设置一样只允许本机界面发起：
        # 别的网站拿不到密钥明文，但能借用户的额度发请求。
        if body.overrides is not None:
            _require_local_origin(request)

        session_id = (body.session_id or "").strip()
        rewind_turn_id = (body.rewind_turn_id or "").strip() or None
        if rewind_turn_id and not session_id:
            # 回溯必须有明确的会话：没有 session_id 时下面会新建一个空会话，
            # 这里的「最后一轮」根本不存在，应当直接拒绝而不是默默建会话。
            raise InvalidRequest("rewind_turn_id 需要同时给出 session_id")
        if session_id:
            session = self.store.get_session(session_id)
            if session is None:
                raise NotFound(f"未知会话：{session_id}")
        else:
            session = self.store.create_session(title="", model=body.model)
            session_id = str(session["id"])

        generation_id = body.generation_id or f"{session_id}:{request_id}"
        self._runner.resume(session_id)

        if body.resume:
            return self._resume(request, encoder, generation_id, body, request_id)

        if rewind_turn_id:
            if body.tool_decisions:
                raise InvalidRequest("回溯重发的请求不能再带 tool_decisions")
            self._rewind_turn(
                session_id=session_id,
                turn_id=rewind_turn_id,
                reason=body.rewind_reason,
            )

        resuming = bool(body.tool_decisions)
        if resuming and body.items:
            raise InvalidRequest("带 tool_decisions 的恢复请求不能再带新的 items")

        if resuming:
            tool_runtime = self._tool_runtime()
            for call_id, decision in body.tool_decisions.items():
                # 恢复挂起的调用：审批走审批表，提问走提问表（回答已由回答端点落库）。
                tool_runtime.resume_call(
                    call_id,
                    session_id=session_id,
                    decision=decision,
                )

        # 会话正忙：不拒绝，把这条消息放进收件箱排队（对齐 DSH 的 inbox 语义），
        # 回一个极短的 SSE 让前端正常收尾；真正的执行由 runner 在本轮结束后接管。
        if not resuming and not body.resume and self._session_busy(session_id):
            queued_text = "\n".join(
                item.text().strip()
                for item in body.items
                if item.type == "message" and item.role == "user" and item.text().strip()
            )
            if queued_text or any(has_attachment_refs(item.content) for item in body.items):
                item = self.inbox.enqueue(
                    session_id,
                    target="next_turn",
                    text=queued_text or "（附件）",
                    # 带附件的排队消息必须整条留着：只存正文会把图丢掉。
                    items=[entry.model_dump(exclude_none=True) for entry in body.items],
                )
                self._runner.resume(session_id)
                self._runner.kick(session_id)

                async def queued_body() -> AsyncIterator[bytes]:
                    yield _sse_frame(
                        "session.started",
                        {"session_id": session_id, "generation_id": generation_id},
                    )
                    yield _sse_frame(
                        "queued",
                        {
                            "session_id": session_id,
                            "inbox_id": item["id"],
                            "text": queued_text[:200],
                        },
                    )
                    yield _sse_frame(
                        "done", {"finish_reason": "queued", "session_id": session_id}
                    )

                return StreamingResponse(
                    queued_body(),
                    status_code=200,
                    headers=_sse_headers(request_id, generation_id),
                )

        session, session_id, generation_id, request_id, req, rc, context = await self._prepare_turn(
            session=session,
            session_id=session_id,
            body=body,
            request_id=request_id,
            client=request.headers.get("X-Portico-Client") or "web",
            path=request.url.path,
            resuming=resuming,
        )
        duplicate = context.get("duplicate_of")
        if duplicate is not None:
            # 同一 rpcId 的重放：不再生成一轮，直接回「已受理」的原结果。继续跑会拿
            # 原 turn_id 从 seq 1 重新写事件，撞 (session_id, turn_id, seq) 唯一索引。
            return self._duplicate_response(
                session_id=session_id,
                request_id=request_id,
                duplicate=duplicate,
            )
        runtime = self._ctx.runtime
        # 记下「这个 rpcId 已提交」，重试时据此判重（幂等）。只在首次受理时记，
        # 重试直接沿用原来的 turn_id 与结果。
        rpc_id = str(body.metadata.get("rpc_id") or "").strip() or None
        if rpc_id and context.get("duplicate_of") is None:
            with contextlib.suppress(Exception):
                self.store.log.record_submitted(
                    session_id=session_id,
                    rpc_id=rpc_id,
                    turn_id=generation_id,
                    response={
                        "accepted": True,
                        "generation_id": generation_id,
                        "request_id": request_id,
                    },
                )
        events = runtime.stream_chat(req, rc)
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

        # 生成搬进后台 task：HTTP 响应体只是读者。客户端断开（iOS 切后台、
        # 锁屏、断网）只减少读者，/chat/stop 才是唯一的取消入口。
        run = _TurnStream(
            request_id=request_id,
            session_id=session_id,
            generation_id=generation_id,
        )
        self._streams[generation_id] = run
        self._runs_by_request[request_id] = run
        self._running[session_id] = {"request_id": request_id, "task": None, "run": run}
        task = asyncio.create_task(self._pump(run, frames))
        run.task = task
        self._running[session_id]["task"] = task
        # 先把首个读者挂上，再让泵开跑：否则 session.started 可能在被迭代前就被丢掉。
        reader = run.attach()
        self._set_replay_buffering(run, True)

        async def body() -> AsyncIterator[bytes]:
            """读者：从后台 task 的帧队列里取数据；断开只 detach，不取消生成。"""
            try:
                while True:
                    chunk = await reader.queue.get()
                    if chunk is None:
                        break
                    yield chunk
            finally:
                run.detach(reader)
                # 正常结束不关缓冲（保留轮末回放）；只有断连才关，掉线后只落盘。
                if not run.finished and not run.readers:
                    self._set_replay_buffering(run, False)

        return StreamingResponse(
            body(),
            status_code=200,
            headers=_sse_headers(request_id, generation_id),
        )

    async def _pump(self, run: _TurnStream, frames: Any) -> None:
        """后台消费编码器：读者在就发，没人看就丢；落库与生成不受连接影响。

        整轮期间持有会话写租约（判据 13）：租约绑定到这条后台任务而不是 HTTP
        请求——客户端断开后生成仍会跑完，租约必须跟着生成走，不能跟着连接走。
        """
        try:
            with self._writer_lease(run.session_id):
                async for chunk in frames:
                    run.fanout(chunk)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 生成失败已在事件流里体现，这里只记日志
            LOGGER.exception("生成轮异常退出：%s", run.generation_id)
        finally:
            run.close()
            if self._streams.get(run.generation_id) is run:
                self._streams.pop(run.generation_id, None)
            if self._runs_by_request.get(run.request_id) is run:
                self._runs_by_request.pop(run.request_id, None)
            entry = self._running.get(run.session_id)
            if entry is not None and entry.get("request_id") == run.request_id:
                self._running.pop(run.session_id, None)
            # 本轮结束后看看收件箱里有没有排队的：有就由网关直接开下一轮
            if not self._stopping:
                self._runner.kick(run.session_id)

    def _set_replay_buffering(self, run: _TurnStream, enabled: bool) -> None:
        """有读者才留回放帧；掉线后只落盘（会话同步流按轮重放）。"""
        encoder = self._ctx.capabilities.get("stream_encoder") if self._ctx else None
        setter = getattr(encoder, "set_buffering", None)
        if callable(setter):
            with contextlib.suppress(Exception):
                setter(run.generation_id, enabled)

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
        # 终止状态：轨迹事件缺席（取消/异常打断）时用它补一条 turn.end
        last_finish: str | None = None
        saw_error = False
        #: 事件落库失败：本轮必须失败，不能「执行继续、轨迹没了」。
        write_failed: Exception | None = None
        #: 一次模型尝试的 delta 打包成 compact records（对齐 DSH 的
        #: AssistantStreamAccumulator：dt[] + texts[]/args[]，无损）。
        packer = StreamPacker()

        def write_event(*, seq: int, event_type: str, payload: dict[str, Any]) -> None:
            """落一条事件；失败必须显式报错（线上出现过「执行继续、事件静默丢失」）。"""
            try:
                store.append_event(
                    session_id=session_id,
                    turn_id=turn_id,
                    seq=seq,
                    type=event_type,
                    payload=payload,
                )
            except Exception as exc:
                LOGGER.error(
                    "轮次事件落库失败（session=%s turn=%s seq=%s type=%s）：%s",
                    session_id,
                    turn_id,
                    seq,
                    event_type,
                    exc,
                )
                raise

        def flush_stream() -> None:
            records = packer.snapshot()
            if not records:
                return
            seq = packer.first_seq or 0
            packer.clear()
            write_event(
                seq=seq,
                event_type="assistant.stream",
                payload={
                    "type": "assistant.stream",
                    "request_id": request_id,
                    "start_seq": seq,
                    "records": records,
                },
            )

        def write_context() -> None:
            bounds = list(pending.get("bound") or [])
            payload = {
                "session_id": session_id,
                "turn_id": turn_id,
                "message_id": context.get("message_id"),
                "alias": context.get("alias"),
                # 只记第一轮：写这一行时后面的模型回合还没开始。
                # 工具循环里后续各轮各自落一行 `request.bound`（带 round 序号）。
                "round": 1,
                "request": bounds[0] if bounds else None,
                "compactions": list(pending.get("compactions") or []),
            }
            try:
                row = store.append_event(
                    session_id=session_id,
                    turn_id=turn_id,
                    seq=0,
                    type="turn.context",
                    payload=payload,
                )
            except Exception as exc:
                LOGGER.error(
                    "轮次上下文落库失败（session=%s turn=%s）：%s", session_id, turn_id, exc
                )
                raise
            self._trace_note(session_id, bounds[0] if bounds else None, row)
            self._record_model_selection(
                session_id=session_id,
                turn_id=turn_id,
                context=context,
                request=bounds[0] if bounds else None,
            )
            pending["context_written"] = True
            # 之前排队的 turn.start/step.start 在上下文之后补写，保持 seq 0 在最前。
            self._flush_trajectory(pending)

        try:
            async for ev in events:
                if not wrote_context:
                    wrote_context = True
                    try:
                        write_context()
                    except Exception as exc:
                        # 第一行都写不进去，这一轮没有可回放的锚点：立刻失败。
                        write_failed = exc
                        yield self._storage_error_event(request_id, 1)
                        raise
                    # 请求真的被接住了：把这一轮的模型选择从 pending 挪到
                    # lastUsed（对齐 DSH 的「匹配请求头清 pending」）。
                    self._settle_model_selection(session_id)
                ev_type = str(getattr(ev, "type", "unknown"))
                if ev_type in ("text.delta", "reasoning.delta", "tool_call.delta"):
                    # 实时通道照常发 delta；落库只留一条无损 compact stream。
                    packer.push(ev, time.time_ns() // 1_000_000)
                    yield ev
                    continue
                if ev_type in ("text.done", "reasoning.done"):
                    # done 只是实时通道的收尾；正文/推理已在 compact records 里。
                    yield ev
                    continue
                if ev_type in ("end", "error"):
                    flush_stream()
                if ev.type == "end":
                    last_finish = ev.finish_reason
                elif ev.type == "error":
                    saw_error = True
                try:
                    write_event(
                        seq=int(getattr(ev, "seq", 0) or 0),
                        event_type=str(getattr(ev, "type", "unknown")),
                        payload=ev.model_dump(exclude_none=True),
                    )
                except Exception as exc:
                    write_failed = exc
                    yield self._storage_error_event(
                        request_id, int(getattr(ev, "seq", 0) or 0)
                    )
                    raise
                yield ev
        finally:
            if not wrote_context:
                write_context()
            flush_stream()
            pending = self._pending.get(request_id) or {}
            # 轨迹事件已由 _on_turn_event 逐条落库；只有写入失败的才在这里补。
            self._flush_trajectory(pending)
            trajectory = list(pending.get("trajectory_pending") or [])
            if not pending.get("turn_end_written") and not any(
                item["type"] == "turn.end" for item in trajectory
            ):
                storage_failed = write_failed is not None or bool(pending.get("write_failed"))
                status = (
                    "failed"
                    if saw_error or storage_failed
                    else ("cancelled" if last_finish == "cancelled" else "completed")
                )
                turn_end_payload: dict[str, Any] = {
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "request_id": request_id,
                    "status": status,
                    "synthesized": True,
                }
                if storage_failed:
                    # 落库失败的一轮不算成功：把原因写进 turn.end，界面与对账都看得见。
                    turn_end_payload["error"] = {
                        "code": "storage_error",
                        "message": "事件或条目落库失败，本轮已判定失败；详情见服务端日志。",
                    }
                pending.setdefault("trajectory_pending", []).append(
                    {"type": "turn.end", "payload": turn_end_payload}
                )
                self._flush_trajectory(pending)
                trajectory = list(pending.get("trajectory_pending") or [])
            if trajectory:
                LOGGER.warning("仍有 %d 条轨迹事件未能落库", len(trajectory))
            # 与 _on_llm_completed 的分工：那边只写消息，这里收尾清理
            self._pending.pop(request_id, None)
            close = getattr(events, "aclose", None)
            if close is not None:
                with contextlib.suppress(BaseException):
                    await close()

    @staticmethod
    def _storage_error_event(request_id: str, seq: int) -> StreamEvent:
        """落库失败时补一帧 error：本轮必须失败，不能「执行继续、轨迹没了」。"""
        return StreamEvent(
            type="error",
            seq=max(1, seq),
            request_id=request_id,
            code="storage_error",
            message="本轮事件落库失败，生成已中止；详情见服务端日志。",
            retryable=False,
        )

    def _duplicate_response(
        self,
        *,
        session_id: str,
        request_id: str,
        duplicate: dict[str, Any],
    ) -> StreamingResponse:
        """同一 rpcId 的重放：不重新生成，只回原来的受理结果。

        重放继续跑会沿用原 `turn_id` 而从 `seq 1` 重新发事件，`(session_id,
        turn_id, seq)` 唯一索引当场冲突（注入复现见 `test_api_v1_rpc_idempotency`）。
        这里回一帧 `duplicate` + `done{finish_reason=duplicate}`，客户端按原轮次
        读历史即可。
        """
        original = str(duplicate.get("turn_id") or "") or None
        accepted = dict(duplicate.get("accepted") or {})

        async def body() -> AsyncIterator[bytes]:
            yield _sse_frame(
                "session.started",
                {"session_id": session_id, "generation_id": original},
            )
            yield _sse_frame(
                "duplicate",
                {
                    "session_id": session_id,
                    "generation_id": original,
                    "accepted": accepted,
                },
            )
            yield _sse_frame("done", {"finish_reason": "duplicate", "session_id": session_id})

        return StreamingResponse(
            body(), status_code=200, headers=_sse_headers(request_id, original)
        )

    def _on_approval_event(self, name: str, payload: Any) -> None:
        """审批状态变化 → 会话日志（判据 9：`approval/asked` 与 `approval/decided` 成对）。

        `asked` 在运行时首次创建审批记录时发出，`decided` 在用户决定（或被新消息
        顶掉而过期）时发出。两者都带 `call_id`，配对检查据此进行：
        每一条 asked 都必须有同 call_id 的 decided，否则这轮审批没有结论。

        提问通道走同一个钩子、不同事件名，落成 `question/asked` 与
        `question/decided` 两条独立记录——问题不是审批，配对判据各算各的。

        审计失败**不能**反过来搞坏审批——这里全部吞异常并记日志。
        """
        try:
            session_id = str(getattr(payload, "session_id", "") or "")
            call_id = str(getattr(payload, "call_id", "") or "")
            if not session_id or not call_id:
                return
            is_question = name in ("tool.human_input_asked", "human_input.decided")
            if is_question:
                event_type = "question/asked" if name == "tool.human_input_asked" else (
                    "question/decided"
                )
            else:
                event_type = "approval/asked" if name in (
                    "tool.approval_asked",
                    "approval/asked",
                ) else "approval/decided"
            status = str(getattr(payload, "status", "") or "")
            # 幂等：同一个 (call_id, type, status) 只记一条。同步钩子与事件总线
            # 都会调到这儿（双通道保底），重复记录会让「成对」判据失去意义。
            key = (call_id, event_type, status)
            if key in self._approval_logged:
                return
            self._approval_logged.add(key)
            if len(self._approval_logged) > 4096:
                # 防止长跑进程无限增长：只保留最近的一批。
                self._approval_logged = set(list(self._approval_logged)[-2048:])
            body: dict[str, Any] = {
                "call_id": call_id,
                "name": getattr(payload, "name", ""),
                "request_id": getattr(payload, "request_id", ""),
                "status": status,
                "decision": getattr(payload, "decision", None),
                "created_at": getattr(payload, "created_at", None),
                "decided_at": getattr(payload, "decided_at", None),
            }
            if is_question:
                body["input_id"] = getattr(payload, "input_id", "")
                body["question"] = getattr(payload, "question", "")
                body["options"] = list(getattr(payload, "options", []) or [])
                body["answer"] = getattr(payload, "answer", None)
            # 轮次归属：审批可能发生在挂起轮次里，日志按该轮次归档；
            # 找不到挂起轮次就落到 state 合成轮次（轨迹页按类型过滤看不到）。
            turn_id = self._approval_turn.get(session_id) or STATE_TURN
            # 复用当前已持有的租约：审批发生在整轮生成期间，那一轮已经持着
            # 会话写租约；这里再取一把不同 owner 的会自撞（判据 13 会拒掉自己）。
            with self.store.log.lease(session_id, owner=self.store.log.current_owner):
                self.store.log.append(
                    session_id=session_id,
                    turn_id=turn_id,
                    type=event_type,
                    payload=body,
                )
        except Exception as exc:  # noqa: BLE001 - 审计失败不影响审批
            LOGGER.warning("审批事件落日志失败（%s）：%s", name, exc)

    def _mark_turn_suspended(self, session_id: str, turn_id: str) -> None:
        """在会话日志里记一条 `turn/suspended`：轮次还开着，只是等人工确认（判据 9）。

        这条事件让「turn 是否打开」可以被纯日志判定：
        `turn/start` 之后没有 `turn/end`/`turn/failed`，但有 `turn/suspended`，
        就说明这一轮挂在审批上。恢复时再补真正的收口事件。

        重复记录是幂等的：同一轮只记一条。
        """
        try:
            existing = self.store.log.events(session_id, types=("turn/suspended",))
            if any(event["turn_id"] == turn_id for event in existing):
                return
            with self.store.log.lease(session_id, owner=self.store.log.current_owner):
                self.store.log.append(
                    session_id=session_id,
                    turn_id=turn_id,
                    type="turn/suspended",
                    payload={"reason": "awaiting_approval"},
                )
            # 保持轮次归属：后续的审批事件仍归这一轮。
            self._approval_turn[session_id] = turn_id
        except Exception as exc:  # noqa: BLE001 - 审计失败不影响生成
            LOGGER.warning("记录 turn/suspended 失败（%s）：%s", turn_id, exc)

    def _on_turn_event(self, name: str, payload: dict[str, Any]) -> None:
        """轨迹事件（turn / step / tool）逐条落库：生成中就能看到步骤进度。"""
        request_id = payload.get("request_id")
        if not request_id:
            return
        pending = self._pending.get(request_id)
        if pending is None:
            return
        event_type = TURN_EVENT_TYPES.get(name, name)
        session_id = str(pending["session_id"])
        turn_id = str(pending["turn_id"])
        if event_type == "turn.start":
            # 挂起期间 turn 保持打开（判据 9）：登记这一轮的归属，审批事件按它
            # 归档到同一轮，而不是落到 state 合成轮次。
            self._approval_turn[session_id] = turn_id
            session = self.store.get_session(session_id)
            self.store.set_resume_marker(
                session_id=session_id,
                turn_id=turn_id,
                title=str((session or {}).get("title") or ""),
            )
        elif event_type == "turn.end":
            if pending.get("write_failed"):
                # 条目没落库（失败原因在 _on_llm_completed 记过）：这一轮不算成功，
                # 在 turn.end 上也标成 failed，别让界面/对账把它当正常收尾。
                payload = {
                    **payload,
                    "status": "failed",
                    "error": {
                        "code": "storage_error",
                        "message": "条目落库失败，本轮判定失败；详情见服务端日志。",
                    },
                }
            status = str(payload.get("status") or "")
            request_id = str(payload.get("request_id") or turn_id.rsplit(":", 1)[-1])
            suspended = bool(payload.get("suspended"))
            # 判据 9：审批挂起期间 turn 必须保持打开。管线在挂起时仍会发一条
            # turn.end（suspended=True）——那条**不算轮次结束**：不删 resume
            # marker、不注销轮次归属，并在日志里补一条 turn/suspended 标记
            # 「这一轮还在跑，只是等人」。
            if suspended:
                self._mark_turn_suspended(session_id, turn_id)
            elif status in ("completed", "failed"):
                self._approval_turn.pop(session_id, None)
                self.store.delete_resume_marker(session_id)
            elif status == "cancelled":
                # /chat/stop 是用户主动停：删 marker；进程 dispose/停机则保留
                if request_id in self._user_stops:
                    self._user_stops.discard(request_id)
                    self.store.delete_resume_marker(session_id)
            raw_error = payload.get("error")
            error_code = (
                str(raw_error.get("code") or "") if isinstance(raw_error, dict) else ""
            )
            self._maybe_schedule_goal_round(
                session_id,
                request_id=request_id,
                status=status,
                finish_reason=str(payload.get("finish_reason") or ""),
                suspended=suspended,
                error_code=error_code or None,
            )
        pending.setdefault("trajectory_pending", []).append(
            {"type": event_type, "payload": payload}
        )
        # turn.context 必须先落（seq 0），所以首帧之前先排队，写好上下文再冲刷。
        if pending.get("context_written"):
            self._flush_trajectory(pending)

    def _flush_trajectory(self, pending: dict[str, Any]) -> None:
        """把排队的轨迹事件按 TRAJECTORY_SEQ_BASE 顺序写入；失败的留到下次。"""
        queued = list(pending.get("trajectory_pending") or [])
        if not queued:
            return
        pending["trajectory_pending"] = []
        for position, item in enumerate(queued):
            index = int(pending.get("trajectory_index", 0))
            try:
                self.store.append_event(
                    session_id=pending["session_id"],
                    turn_id=pending["turn_id"],
                    seq=TRAJECTORY_SEQ_BASE + index,
                    type=item["type"],
                    payload=item["payload"],
                )
            except Exception as exc:  # noqa: BLE001 - 留给 finally 再试
                LOGGER.warning(
                    "写入轨迹事件失败（session=%s turn=%s type=%s seq=%s）：%s",
                    pending.get("session_id"),
                    pending.get("turn_id"),
                    item["type"],
                    TRAJECTORY_SEQ_BASE + index,
                    exc,
                )
                pending["trajectory_pending"] = queued[position:]
                return
            pending["trajectory_index"] = index + 1
            if item["type"] == "turn.end":
                pending["turn_end_written"] = True

    def _on_turn_filler(self, name: str, payload: dict[str, Any]) -> None:
        """退化正文留痕：折叠后的原文尾部落一条状态事件（诊断用，不进模型）。"""
        del name
        request_id = str(payload.get("request_id") or "")
        if not request_id:
            return
        pending = self._pending.get(request_id)
        if pending is None:
            return
        with contextlib.suppress(Exception):
            self.store.append_state_event(
                session_id=str(pending["session_id"]),
                type="turn.filler",
                payload={
                    "request_id": request_id,
                    "round": payload.get("round"),
                    "reason": payload.get("reason"),
                    "chars": payload.get("chars"),
                    "tail": payload.get("tail"),
                },
            )

    def _on_turn_progress(self, name: str, payload: dict[str, Any]) -> None:
        """实时进度：只更新内存里的 running 状态，不落库（避免事件膨胀）。"""
        del name
        run = self._runs_by_request.get(str(payload.get("request_id") or ""))
        if run is None:
            return
        run.progress = {
            key: payload.get(key)
            for key in (
                "round",
                "tool_calls",
                "written_files",
                "created_files",
                "compactions",
                "elapsed_ms",
                "input_tokens",
                "output_tokens",
            )
        }

    def _on_turn_suspicious(self, name: str, payload: dict[str, Any]) -> None:
        """记下「模型只回计划、没有工具调用」的收尾信号。

        这一步发生在 `llm.completed` 之前，所以 `_on_llm_completed` 落库时
        可以给最后一条正文打上 `suspicious_end`，界面据此提示「像是没说完」。
        """
        del name
        request_id = str(payload.get("request_id") or "")
        pending = self._pending.get(request_id)
        if pending is None:
            return
        pending["suspicious_end"] = True
        pending["dangling_nudges"] = int(payload.get("nudges") or 0)

    def _trace_request(self, session_id: str, summary: Any) -> Any:
        """把内核发来的完整请求摘要换成落库用的形式。

        默认写瘦身引用：items 只留类型 / call_id / 字符数 / 摘要，header（工具集 + 系统块）
        只在摘要首次出现时写全量，其余各行用 `ref` 指向那一行。`request_trace_full`
        打开时原样返回（逐字回放）。
        """
        if not isinstance(summary, dict):
            return summary
        if bool(getattr(self._ctx.config, "request_trace_full", False)):
            return summary
        digest = header_digest(
            list(summary.get("tools") or []), list(summary.get("system_blocks") or [])
        )
        last = self._trace_headers.get(session_id)
        if last is None:
            last = self._seed_trace_header(session_id)
        if last is not None and last.get("digest") == digest:
            return slim_request(summary, header_full=False, header_ref=last.get("ref"))
        return slim_request(summary, header_full=True)

    def _seed_trace_header(self, session_id: str) -> dict[str, Any] | None:
        """进程重启后从库里最近一行播种 header 缓存。

        不播种的话，每个会话重启后的第一个回合都要重写一次全量 header；读一行就够。
        """
        if session_id in self._trace_seeded:
            return None
        self._trace_seeded.add(session_id)
        try:
            row = self.store.latest_request_trace(session_id)
        except Exception as exc:  # noqa: BLE001 - 播种失败只是多写一次全量 header
            LOGGER.warning("读取最近一次请求留痕失败：%s", exc)
            return None
        if row is None:
            return None
        request = (row.get("payload") or {}).get("request")
        if not is_slim(request):
            return None
        header = request["header"]
        if header.get("full"):
            ref: Any = {
                "turn_id": row["turn_id"],
                "seq": row["seq"],
                "stream_seq": row["stream_seq"],
            }
        else:
            ref = header.get("ref")
        if not isinstance(ref, dict):
            return None
        seeded = {"digest": header.get("digest"), "ref": ref}
        self._trace_headers[session_id] = seeded
        return seeded

    def _trace_note(self, session_id: str, traced: Any, row: dict[str, Any]) -> None:
        """这一行带了全量 header：记下它的位置，供后续同摘要的各行引用。"""
        if not is_slim(traced):
            return
        header = traced["header"]
        if not header.get("full"):
            return
        self._trace_headers[session_id] = {
            "digest": header.get("digest"),
            "ref": {
                "turn_id": row["turn_id"],
                "seq": row["seq"],
                "stream_seq": row["stream_seq"],
            },
        }

    def _on_request_bound(self, name: str, payload: dict[str, Any]) -> None:
        """收下管线发来的「模型这一轮实际收到什么」。

        工具循环会跑好几轮模型回合，每轮发一次。第一轮并进 `turn.context`；
        之后的各轮单独落一行 `request.bound`（seq 取负数，排在响应事件之前），
        否则回放时只看得到其中一轮，排查「模型到底看没看到工具结果」就无从下手。

        落库前换成瘦身引用（见 `_trace_request`）：一轮几百个回合时，完整摘要既撑爆库
        也撑爆内存（实测单行 331 KB、单轮 91 MB），而判别「看没看到那条工具结果」
        只需要 call_id。行本身、round 与 seq 一律保留。
        """
        request_id = payload.get("request_id")
        if not request_id:
            return
        pending = self._pending.get(request_id)
        if pending is None:
            return
        session_id = str(pending["session_id"])
        bound = self._trace_request(session_id, payload.get("request"))
        bounds = pending.setdefault("bound", [])
        bounds.append(bound)
        if not pending.get("context_written"):
            return
        try:
            # turn.context 占了 seq 0，响应事件从 1 开始；后续各轮排在响应之后。
            row = self.store.append_event(
                session_id=session_id,
                turn_id=pending["turn_id"],
                seq=LATE_EVENT_SEQ_BASE + len(bounds),
                type="request.bound",
                payload={"round": len(bounds), "request": bound},
            )
            self._trace_note(session_id, bound, row)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("写入请求留痕失败：%s", exc)

    def _record_model_selection(
        self,
        *,
        session_id: str,
        turn_id: str,
        context: dict[str, Any],
        request: dict[str, Any] | None,
    ) -> None:
        """把这一轮「谁来做」记成 `model/selection`（规格 §2.3）。

        只记完整选择，**不进模型历史**：它描述的是路由，不是模型看到的内容。
        挂进会话日志而不是 `messages`，所以派生历史时天然被排除在外
        （`derive_messages` 只认四类历史事件）。
        """
        try:
            bound = request or {}
            deployment = bound.get("deployment") or {}
            payload = {
                "alias": context.get("alias"),
                "provider": deployment.get("provider") or bound.get("request_vendor"),
                "model": bound.get("model"),
                "deployment": deployment.get("name") or deployment.get("id"),
                "requested_model": bound.get("requested_model"),
                "turn_id": turn_id,
                "status": "pending",
            }
            self.store.log.append(
                session_id=session_id,
                turn_id=turn_id,
                type="model/selection",
                payload=payload,
            )
            self._model_pending[session_id] = dict(payload)
        except Exception as exc:  # noqa: BLE001 - 留痕失败不影响生成
            LOGGER.warning("记录模型选择失败（%s）：%s", turn_id, exc)

    def _settle_model_selection(self, session_id: str) -> None:
        """这一轮真正发出去了：把 pending 清掉（对齐 DSH 的匹配清除）。"""
        pending = self._model_pending.pop(session_id, None)
        if not pending:
            return
        try:
            self.store.log.append(
                session_id=session_id,
                turn_id=str(pending.get("turn_id") or STATE_TURN),
                type="model/selection",
                payload={**pending, "status": "settled"},
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("落定模型选择失败（%s）：%s", session_id, exc)

    def model_selection(self, session_id: str) -> dict[str, Any]:
        """当前模型选择投影（见 `project_model_selection`）。"""
        try:
            return project_model_selection(self.store.log.events(session_id))
        except Exception:  # noqa: BLE001 - 读不到就当没有
            return {"lastUsed": None, "pending": None}

    #: checkpoint 事件的正文上限：它是诊断快照，不是给模型的内容。
    _CHECKPOINT_MAX_CHARS = 32_000

    def _commit_deferred_surface(
        self,
        session_id: str,
        candidate: dict[str, Any],
        seqs: list[int],
    ) -> None:
        """轮末补提交 checkpoint：本轮条目已落库，位置能映射成 messages.seq。"""
        through = resolve_deferred_through(candidate, seqs)
        if not through:
            return
        try:
            surface = self._store.context_surface(session_id) or {}
            committed = self._store.commit_context_checkpoint(
                session_id,
                summary_md=str(candidate.get("summary_md") or ""),
                facts=candidate.get("facts") or [],
                anchors=candidate.get("anchors") or {},
                pins=[],
                material_from_seq=int(candidate.get("material_from") or 0),
                material_through_seq=int(through),
                evidence_from_seq=int(candidate.get("evidence_from") or 0),
                evidence_through_seq=int(through),
                trigger=str(candidate.get("trigger") or "pressure"),
                expected_revision=(
                    int(surface["revision"]) if surface.get("revision") is not None else None
                ),
                keep_versions=3,
            )
        except Exception as exc:  # noqa: BLE001 - 补提交失败不影响落库
            LOGGER.warning("延后落库失败（session=%s）：%s", session_id, exc)
            return
        with contextlib.suppress(Exception):
            self.store.append_state_event(
                session_id=session_id,
                type="context.compaction.surface_deferred",
                payload={
                    "through_seq": int(through),
                    "committed": bool(committed),
                    "checkpoint_id": (committed or {}).get("checkpoint_id"),
                },
            )

    def _on_context_compacted(self, name: str, payload: dict[str, Any]) -> None:
        """收下压缩留痕：被裁掉的内容模型这一轮没看到，但用户要能查到。"""
        request_id = payload.get("request_id")
        if not request_id:
            return
        pending = self._pending.get(request_id)
        if pending is None:
            return
        records = pending.setdefault("compactions", [])
        record = {
            "trigger": payload.get("trigger"),
            "dropped_count": payload.get("dropped_count"),
            "kept_items": payload.get("kept_items"),
            "estimated_tokens_before": payload.get("estimated_tokens_before"),
            "estimated_tokens_after": payload.get("estimated_tokens_after"),
            "context_window": payload.get("context_window"),
            # 窗口这个数字从哪来：`fallback` 表示是猜的（查不到型号窗口）。
            "context_window_source": payload.get("context_window_source"),
            "summarized": bool(payload.get("summarized")),
            "summary_chars": int(payload.get("summary_chars") or 0),
            "dropped": payload.get("dropped") or [],
        }
        # 分层留痕（HLCC）：钉住/句柄/去重各多少、摘要走了哪条路。
        # 只在有值时落库，旧版本插件发的压缩事件不会多出一个空字段。
        if payload.get("layers"):
            record["layers"] = payload["layers"]
        if payload.get("surface"):
            # 持久 surface 提交结果（两组 range / revision / facts 预算）。
            record["surface"] = payload["surface"]
        records.append(record)
        # 本轮压不了（新条目还没有 seq / 提交失败）时，压缩插件会留一份延后落库的
        # 候选；轮末条目落库拿到 seq 后在这里补提交。
        if payload.get("surface_candidate"):
            pending["surface_candidate"] = payload["surface_candidate"]
        # `turn.context` 每轮只写一次，第二次以后的压缩以前查不到。这里补一条
        # 状态事件：事件流里每次压缩都看得见（不带 dropped 明细，避免事件膨胀）。
        with contextlib.suppress(Exception):
            self.store.append_state_event(
                session_id=str(pending["session_id"]),
                type="context.compacted",
                payload={
                    "request_id": request_id,
                    "conversation_id": payload.get("conversation_id"),
                    **{
                        key: record[key]
                        for key in (
                            "trigger",
                            "dropped_count",
                            "kept_items",
                            "estimated_tokens_before",
                            "estimated_tokens_after",
                            "context_window",
                            "context_window_source",
                            "summarized",
                            "summary_chars",
                        )
                    },
                    **({"surface": record["surface"]} if record.get("surface") else {}),
                },
            )
        # 压缩后模型到底看到了什么（摘要 + 账本 + 句柄）以前查不到，
        # 复盘「是不是摘要把文风带歪了」只能猜。单独落一条事件，别混进
        # `context.compacted`（那条要给前端同步、payload 要小）。
        checkpoint_text = payload.get("checkpoint_text")
        if checkpoint_text:
            with contextlib.suppress(Exception):
                self.store.append_state_event(
                    session_id=str(pending["session_id"]),
                    type="context.checkpoint",
                    payload={
                        "request_id": request_id,
                        "conversation_id": payload.get("conversation_id"),
                        "trigger": payload.get("trigger"),
                        "chars": len(checkpoint_text),
                        "text": checkpoint_text[: self._CHECKPOINT_MAX_CHARS],
                    },
                )

    #: 压缩阶段事件只落这些字段：事件流同时是同步通道，payload 别撑大。
    _COMPACTION_PHASE_FIELDS = (
        "request_id",
        "conversation_id",
        "trigger",
        "status",
        "previous",
        "compacted",
        "duration_ms",
        "dropped_count",
        "kept_items",
        "estimated_tokens_before",
        "estimated_tokens_after",
        "context_window",
        "error",
    )

    def _on_context_compaction_note(self, name: str, payload: dict[str, Any]) -> None:
        """落库诊断事件：skipped / full_recompress 各落一条，供复盘与回归门禁。

        以前这两类信息只在内核日志里，事件流和会话页都看不到——「为什么每轮
        起手都要重压一遍」「落库到底卡在哪」只能靠猜。
        """
        session_id = str(payload.get("conversation_id") or "")
        if not session_id:
            return
        with contextlib.suppress(Exception):
            self.store.append_state_event(
                session_id=session_id,
                type=name,
                payload={
                    key: payload[key]
                    for key in (
                        "request_id",
                        "reason",
                        "status",
                        "estimated_tokens",
                        "estimated_tokens_before",
                        "context_window",
                        "surface",
                    )
                    if key in payload
                },
            )

    def _on_context_compaction_phase(self, name: str, payload: dict[str, Any]) -> None:
        """压缩事务留痕：真正压过（ok/failed）才把 start/end 成对写进事件流。

        管线每回合都会发一对 start/end（342 回合就是 684 条），但绝大多数是
        `status=skipped`——那不是压缩，是「检查过、没压」。所以 start 只进内存
        缓冲，等 end 到达时再决定：skipped 直接丢掉，ok/failed 才把两条一起落库。
        这样一次压缩才两条事件，不会把事件流撑回复盘里那种规模。
        """
        request_id = payload.get("request_id")
        if not request_id:
            return
        pending = self._pending.get(request_id)
        if pending is None:
            return
        body = {
            key: payload[key] for key in self._COMPACTION_PHASE_FIELDS if key in payload
        }
        if name.endswith(".start"):
            # 只缓冲，不落库；上限 64 条，丢了也只影响审计不影响主流程。
            if len(self._compaction_starts) >= 64:
                self._compaction_starts.pop(next(iter(self._compaction_starts)))
            self._compaction_starts[request_id] = (name, body, str(pending["session_id"]))
            return
        buffered = self._compaction_starts.pop(request_id, None)
        if body.get("status") == "skipped":
            return
        events: list[tuple[str, dict[str, Any], str]] = []
        if buffered is not None:
            events.append(buffered)
        events.append((name, body, str(pending["session_id"])))
        with contextlib.suppress(Exception):
            for event_name, event_body, session_id in events:
                self.store.append_state_event(
                    session_id=session_id, type=event_name, payload=event_body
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
        run = self._streams.get(generation_id)
        if run is not None and not run.finished:
            # 生成还在跑：接回活流，而不是回一次性快照（快照永远补不出 done）。
            replay = (
                encoder.replay(generation_id, last_event_id)
                if last_event_id is not None
                else None
            )
            if replay is None:
                return self._stream_expired(
                    request_id, generation_id, last_event_id, retryable=True
                )
            reader = run.attach()
            self._set_replay_buffering(run, True)

            async def resumed_body() -> AsyncIterator[bytes]:
                try:
                    for frame in replay:
                        yield frame
                    while True:
                        chunk = await reader.queue.get()
                        if chunk is None:
                            break
                        yield chunk
                finally:
                    run.detach(reader)
                    if not run.finished and not run.readers:
                        self._set_replay_buffering(run, False)

            return StreamingResponse(
                resumed_body(),
                status_code=200,
                headers=_sse_headers(request_id, generation_id),
            )
        replay = getattr(encoder, "replay", None)
        frames = None
        if replay is not None and last_event_id is not None:
            frames = replay(generation_id, last_event_id)
        if frames is None:
            return self._stream_expired(
                request_id, generation_id, last_event_id, retryable=False
            )
        return Response(
            content=b"".join(frames),
            status_code=200,
            headers=_sse_headers(request_id, generation_id),
        )

    def _stream_expired(
        self,
        request_id: str,
        generation_id: str,
        last_event_id: int | None,
        *,
        retryable: bool,
    ) -> Response:
        frame = _sse_frame(
            "error",
            {
                "code": "stream_expired",
                "message": (
                    "流缓冲已过期或生成不存在；这一轮仍在跑的话，请改用会话同步流补齐"
                    if retryable
                    else "流缓冲已过期或生成不存在，请重新生成"
                ),
                "retryable": retryable,
            },
            event_id=(last_event_id or 0) + 1,
        )
        return Response(
            content=frame,
            status_code=200,
            headers=_sse_headers(request_id, generation_id),
        )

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
            raise GatewayError("计量能力未实现 summary 接口", code="not_implemented", status=501)
        try:
            rows = query(since=since, until=until, group_by=group_by)
        except TypeError:
            rows = query()
        if inspect.isawaitable(rows):
            rows = await rows
        return _aggregate_rows(list(rows or []), group_by)


__all__ = ["Plugin"]

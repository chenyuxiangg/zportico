"""tool.runtime：工具注册表、参数校验、执行与人工审批门。

对标 deepseek-harness 的 `packages/interaction` + `packages/guard`：网关不只是把
工具定义转发给厂商，还要能**判定 → 校验 → 执行 → 回填**，判定这一步可能挂起等
人工确认。

与 dsh 的差别（本轮刻意收窄）：

- 只执行**注册表里有的**工具。请求里声明但没注册的工具一律 `passthrough`——
  客户端自己执行的场景（把 Portico 当纯网关用）行为不变。
- 审批挂起**不保持 SSE 连接**：本轮流在 `tool.approval_required` 后结束，
  用户在界面上点批准，客户端再发一次带 `tool_resume` 的请求接着跑。
  这样网关重启、浏览器断线都不会丢状态，审批记录在库里。
- 不做进程沙箱、不做长时运行工具（归 H-5 / M4）。
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from portico.kernel.errors import Conflict, InvalidRequest, NotFound
from portico.kernel.storage import migrate
from portico.kernel.tooling import (
    TOOL_PROVIDER_CAPABILITY,
    TOOL_RUNTIME_CAPABILITY,
    ApprovalDecision,
    ToolApproval,
    ToolCall,
    ToolDecision,
    ToolFailure,
    ToolOutcome,
    ToolResult,
    ToolSpec,
    render_output,
    validate_arguments,
)
from portico.sdk import PluginBase

LOGGER = logging.getLogger("portico.plugin.tool.runtime")

#: 挂起的调用被新消息顶掉（悬空收口）时回填给模型的话。
EXPIRED_REASON = "这次工具调用没有等到确认就被新的消息顶掉了，已取消。"
DENIED_REASON = "用户拒绝了这次工具调用。"
#: 内置读文件工具的工作区（相对 data_dir，与清单里的 `fs.read:workspace` 对应）。
WORKSPACE_DIR = Path("workspace")


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def _provider_code(text: str) -> str:
    """工具自己的错误码：各 provider 沿用 `[code] message` 约定。

    提取出来放进 `meta.provider_code`，让它不再只活在错误文本里（界面与日志都能
    按码判别），但不进 DSH 的 outcome 码表——那是网关层的失败分类。
    """
    if not text.startswith("["):
        return ""
    end = text.find("]")
    if end <= 1:
        return ""
    code = text[1:end]
    return code if code.replace("_", "").isalnum() else ""


class Config(BaseModel):
    """插件配置（`~/.portico/portico.yaml` 的 `plugins.tool.runtime.config`）。"""

    model_config = ConfigDict(extra="forbid")

    db_name: str = "tool_runtime.db"
    #: 全局放行模式（设计 manual/auto/partition）：
    #: - manual：按工具自己的 requires_approval 问（旧名 per_tool 为别名）；
    #: - auto：一律不问（旧名 never 为别名）；
    #: - partition：只有 auto_approve 白名单内的工具放行，其余一律问（部分放行）。
    #: - always：一律问（保留的旧模式）。
    approval_mode: Literal[
        "manual", "auto", "partition", "per_tool", "never", "always"
    ] = "manual"
    #: `partition` 模式的白名单：工具名，支持 `mcp__*` 这类通配。
    auto_approve: list[str] = []
    #: 工具没声明超时时的默认值。
    default_timeout_s: float = 30.0
    #: 回灌给模型的输出上限。
    max_output_chars: int = 20000
    #: 启用哪些内置工具（`now` / `echo` / `read_text_file`）。
    enabled_builtin: list[str] = ["now", "echo", "read_text_file"]


# ---------- 内置工具 ----------

_BUILTIN_SPECS: dict[str, dict[str, Any]] = {
    "now": {
        "description": "当前时间。没有任何参数。",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        "requires_approval": False,
    },
    "echo": {
        "description": "把一段文本原样返回，用于确认工具链路是通的。",
        "parameters": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "要回显的文本"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        "requires_approval": False,
    },
    "read_text_file": {
        "description": "读取网关工作区里的一个文本文件（相对路径）。需要人工确认。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "相对工作区的路径，例如 notes/todo.md",
                    "minLength": 1,
                }
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "requires_approval": True,
    },
}


class BuiltinTools:
    """内置工具提供者：证明机制能跑通的最小样本，能力层的东西归后续里程碑。"""

    plugin_id = "tool.runtime"

    def __init__(self, *, enabled: list[str], fs: Any, logger: logging.Logger) -> None:
        self._fs = fs
        self._logger = logger
        self._names = [name for name in enabled if name in _BUILTIN_SPECS]

    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(name=name, provider=self.plugin_id, **_BUILTIN_SPECS[name])
            for name in self._names
        ]

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        del context
        if name == "now":
            now = datetime.now().astimezone()
            return {"iso": now.isoformat(), "weekday": now.strftime("%A")}
        if name == "echo":
            return {"text": arguments.get("text", "")}
        if name == "read_text_file":
            return self._read_workspace_file(str(arguments.get("path") or ""))
        raise KeyError(f"未知的内置工具：{name}")

    def _read_workspace_file(self, raw: str) -> dict[str, Any]:
        """读工作区里的文件。

        参数是**相对工作区**的路径，而 ScopedFS 的根是 data_dir，所以要先拼上
        `workspace/`；越界（`../`、绝对路径）由 ScopedFS 的包含性检查挡住。
        """
        rel = raw.strip()
        if not rel:
            raise ValueError("path 不能为空")
        if Path(rel).is_absolute():
            raise PermissionError("path 必须是相对工作区的路径")
        return {"path": rel, "content": self._fs.read_text(str(WORKSPACE_DIR / rel))}


# ---------- 审批存储 ----------


class ApprovalStore:
    """审批记录与会话级授权。同步方法，调用点不得在事务中 await。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def _row(self, row: sqlite3.Row) -> ToolApproval:
        return ToolApproval(
            call_id=row["call_id"],
            session_id=row["session_id"],
            request_id=row["request_id"],
            name=row["name"],
            arguments=json.loads(row["arguments_json"] or "{}"),
            status=row["status"],
            decision=row["decision"],
            created_at=row["created_at"],
            decided_at=row["decided_at"],
        )

    def get(self, call_id: str) -> ToolApproval | None:
        row = self._conn.execute(
            "SELECT * FROM tool_approvals WHERE call_id = ?", (call_id,)
        ).fetchone()
        return self._row(row) if row is not None else None

    def create(
        self,
        *,
        call_id: str,
        session_id: str,
        request_id: str,
        name: str,
        arguments: dict[str, Any],
    ) -> ToolApproval:
        now = utcnow_iso()
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO tool_approvals"
                " (call_id, session_id, request_id, name, arguments_json, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                (
                    call_id,
                    session_id,
                    request_id,
                    name,
                    json.dumps(arguments, ensure_ascii=False),
                    now,
                ),
            )
        return self.get(call_id)  # type: ignore[return-value]

    def set_status(self, call_id: str, *, status: str, decision: str | None) -> ToolApproval | None:
        with self._conn:
            self._conn.execute(
                "UPDATE tool_approvals SET status = ?, decision = ?, decided_at = ? WHERE call_id = ?",
                (status, decision, utcnow_iso(), call_id),
            )
        return self.get(call_id)

    def list(
        self, *, session_id: str, status: str | None = None, limit: int = 100
    ) -> list[ToolApproval]:
        sql = "SELECT * FROM tool_approvals WHERE session_id = ?"
        params: list[Any] = [session_id]
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY created_at ASC LIMIT ?"
        params.append(limit)
        return [self._row(row) for row in self._conn.execute(sql, params).fetchall()]

    def list_all(self, *, status: str | None = None, limit: int = 100) -> list[ToolApproval]:
        sql = "SELECT * FROM tool_approvals"
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at ASC LIMIT ?"
        params.append(limit)
        return [self._row(row) for row in self._conn.execute(sql, params).fetchall()]

    def delete_for_session(self, session_id: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM tool_approvals WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM tool_grants WHERE session_id = ?", (session_id,))

    def has_grant(self, session_id: str, name: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM tool_grants WHERE session_id = ? AND name = ?", (session_id, name)
        ).fetchone()
        return row is not None

    def grant(self, session_id: str, name: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO tool_grants (session_id, name, created_at) VALUES (?, ?, ?)",
                (session_id, name, utcnow_iso()),
            )


# ---------- 运行时 ----------


class ToolRuntime:
    """`tool_runtime` 能力的实现：注册表、判定、执行、审批面。"""

    def __init__(
        self,
        *,
        config: Config,
        capabilities: Any,
        store: ApprovalStore,
        agent_config: Callable[[], Any] | None = None,
    ) -> None:
        self._cfg = config
        self._caps = capabilities
        self._store = store
        #: 取「当前」agent 配置（设置页改完立即生效，不能只在 setup 时读一次）。
        self._agent_config = agent_config

    def _approval_policy(self) -> tuple[str, list[str]]:
        """审批策略：agent 段的当前值优先于插件配置。"""
        mode = self._cfg.approval_mode
        allowed = list(self._cfg.auto_approve)
        if self._agent_config is not None:
            try:
                agent = self._agent_config()
            except Exception:  # noqa: BLE001 - 读配置失败就退回插件配置
                agent = None
            current = getattr(agent, "approval_mode", None)
            if current:
                mode = current
            values = getattr(agent, "auto_approve", None)
            if values is not None:
                allowed = list(values)
        return mode, allowed

    # ----- 注册表 -----

    def _providers(self) -> list[Any]:
        return [b.impl for b in self._caps.providers(TOOL_PROVIDER_CAPABILITY)]

    def registry(self) -> dict[str, ToolSpec]:
        """当前可用的工具：聚合所有 `tool_provider` 能力。

        每次现算——插件启停会直接改能力注册表，缓存会给出过期视图。
        同名工具按能力优先级取第一个（`providers` 已按优先级排序）。
        """
        out: dict[str, ToolSpec] = {}
        for provider in self._providers():
            try:
                specs = provider.tools()
            except Exception as exc:  # noqa: BLE001 - 一个提供者坏了不该拖垮全部
                LOGGER.warning(
                    "工具提供者 %s 列举工具失败：%s", getattr(provider, "plugin_id", "?"), exc
                )
                continue
            for spec in specs:
                if isinstance(spec, ToolSpec) and spec.name not in out:
                    out[spec.name] = spec
        return out

    def list_tools(self) -> list[ToolSpec]:
        return sorted(self.registry().values(), key=lambda s: s.name)

    def resolve(self, name: str) -> ToolSpec | None:
        return self.registry().get(name)

    def _provider_for(self, spec: ToolSpec) -> Any | None:
        for provider in self._providers():
            if getattr(provider, "plugin_id", "") == spec.provider:
                return provider
        return None

    # ----- 判定 -----

    def _needs_approval(self, spec: ToolSpec, session_id: str, requested: bool) -> bool:
        mode, auto_approve = self._approval_policy()
        if mode in ("auto", "never"):
            return False
        if self._store.has_grant(session_id, spec.name):
            return False
        if mode == "always":
            return True
        if mode == "partition":
            # 部分放行：白名单内不问（支持 `mcp__*` 通配），其余一律问。
            return not any(fnmatch.fnmatch(spec.name, pattern) for pattern in auto_approve)
        # manual / per_tool：按工具自己的 requires_approval。
        return bool(spec.requires_approval or requested)

    async def decide(
        self,
        call: ToolCall,
        *,
        session_id: str,
        request_id: str = "",
        requested_approval: bool = False,
    ) -> ToolDecision:
        """这次调用该怎么办：执行、挂起等审批、还是网关不接管。"""
        spec = self.resolve(call.name)
        if spec is None:
            return ToolDecision(action="passthrough", reason=f"工具 {call.name} 未在网关注册")

        if not self._needs_approval(spec, session_id, requested_approval):
            # 用户之前对本工具选了「本会话始终允许」时，后续并行调用直接执行；
            # 但旧的 pending approval 记录必须同步关闭，否则界面/轨迹会一直挂着。
            approval = self._store.get(call.call_id)
            if approval is not None and approval.status == "pending":
                decision = "always" if self._store.has_grant(session_id, spec.name) else "approve"
                self._store.set_status(call.call_id, status="approved", decision=decision)
            return ToolDecision(action="execute", reason="无需审批")

        approval = self._store.get(call.call_id)
        if approval is None:
            approval = self._store.create(
                call_id=call.call_id,
                session_id=session_id,
                request_id=request_id,
                name=call.name,
                arguments=call.arguments,
            )
        if approval.status == "pending":
            return ToolDecision(action="suspend", reason="等待人工确认", approval=approval)
        # approved / denied / expired 都走 execute：由 execute 决定执行还是回填拒绝，
        # 这样模型一定能拿到一条配对的结果，历史不会留下悬空的 tool_calls。
        return ToolDecision(
            action="execute", reason=f"审批已处理：{approval.status}", approval=approval
        )

    def grant(self, session_id: str, tool_name: str) -> None:
        """为子 agent/子会话授予工具授权；用于一次性显式子任务审批。"""
        self._store.grant(session_id, tool_name)

    def has_grant(self, session_id: str, tool_name: str) -> bool:
        return self._store.has_grant(session_id, tool_name)

    # ----- 执行 -----

    async def execute(
        self,
        call: ToolCall,
        *,
        session_id: str,
        request_id: str = "",
        context: dict[str, Any] | None = None,
    ) -> ToolOutcome:
        """校验参数并执行；任何失败都变成一条能回灌给模型的结果，不抛异常。

        `context` 是这次执行的会话上下文（session_id / workspace …），由管线从
        请求元数据组装——工具按会话的工作区解析路径，不信任调用方另行传参。
        """
        del request_id
        spec = self.resolve(call.name)
        if spec is None:
            return ToolOutcome(
                call_id=call.call_id,
                name=call.name,
                status="error",
                output=f"工具 {call.name} 未在网关注册，无法执行。",
                error=ToolFailure(name=call.name, code="UNKNOWN_TOOL"),
            )

        approval = self._store.get(call.call_id)
        if approval is not None and approval.status in ("denied", "expired"):
            reason = DENIED_REASON if approval.status == "denied" else EXPIRED_REASON
            return ToolOutcome(
                call_id=call.call_id,
                name=call.name,
                status="denied",
                output=reason,
                error=ToolFailure(
                    name=call.name,
                    # 过期 = 用户没管就作废了：审批不可用，不是「被拒绝」。
                    code="APPROVAL_REJECTED" if approval.status == "denied" else "APPROVAL_UNAVAILABLE",
                    reason=reason,
                ),
            )

        errors = validate_arguments(spec.parameters, call.arguments)
        if errors:
            detail = "；".join(errors)
            return ToolOutcome(
                call_id=call.call_id,
                name=call.name,
                status="invalid",
                output=f"参数校验未通过：{detail}。请按 schema 修正后重试。",
                error=ToolFailure(name=call.name, code="INVALID_ARGUMENTS", reason=detail),
            )

        provider = self._provider_for(spec)
        if provider is None:
            return ToolOutcome(
                call_id=call.call_id,
                name=call.name,
                status="error",
                output=f"工具 {call.name} 的提供者不可用。",
                error=ToolFailure(name=call.name, code="TOOL_CONTEXT_UNAVAILABLE"),
            )

        started = time.monotonic()
        timeout = spec.timeout_s if spec.timeout_s > 0 else self._cfg.default_timeout_s
        call_context = dict(context) if context else {"session_id": session_id}
        try:
            raw = await asyncio.wait_for(
                provider.execute(call.name, call.arguments, context=call_context),
                timeout=timeout,
            )
        except TimeoutError:
            return ToolOutcome(
                call_id=call.call_id,
                name=call.name,
                status="timeout",
                output=f"工具 {call.name} 执行超过 {timeout:g} 秒，已中止。",
                error=ToolFailure(
                    name=call.name, code="TOOL_TIMEOUT", reason=f"超过 {timeout:g} 秒"
                ),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception as exc:  # noqa: BLE001 - 工具出错要回灌给模型，不能打断整轮
            LOGGER.warning("工具 %s 执行失败：%s", call.name, exc)
            text = str(exc)
            meta: dict[str, Any] = {}
            provider_code = _provider_code(text)
            if provider_code:
                # 工具自己的码（`[code] message` 约定）不再只活在文本里。
                meta["provider_code"] = provider_code
            return ToolOutcome(
                call_id=call.call_id,
                name=call.name,
                status="error",
                output=f"工具 {call.name} 执行失败：{exc}",
                error=ToolFailure(name=call.name, code="TOOL_FAILED", reason=text),
                duration_ms=int((time.monotonic() - started) * 1000),
                meta=meta,
            )

        # 提供者可以返回包装过的 ToolResult（value 回灌模型、meta 只给界面），
        # 也可以直接返回裸值。
        meta: dict[str, Any] = {}
        if isinstance(raw, ToolResult):
            meta = dict(raw.meta)
            raw = raw.value
        text, truncated = render_output(
            raw, max_chars=spec.max_output_chars or self._cfg.max_output_chars
        )
        return ToolOutcome(
            call_id=call.call_id,
            name=call.name,
            status="ok",
            output=text,
            duration_ms=int((time.monotonic() - started) * 1000),
            truncated=truncated,
            meta=meta,
        )

    # ----- 审批面（给 api.v1 用） -----

    def list_approvals(self, *, session_id: str, status: str | None = None) -> list[ToolApproval]:
        # 审批不设过期时间：pending 记录一直等到用户决定，或被新消息顶掉（close_approval）。
        return self._store.list(session_id=session_id, status=status)

    def list_all_approvals(self, *, status: str | None = None) -> list[ToolApproval]:
        return self._store.list_all(status=status)

    def purge_session(self, session_id: str) -> None:
        self._store.delete_for_session(session_id)

    def decide_approval(
        self, call_id: str, *, session_id: str, decision: ApprovalDecision
    ) -> ToolApproval:
        """记录用户的决定。`always` 额外写一条会话级授权。

        同一个决定重复提交是幂等的：界面点「批准」走审批端点，随后的恢复请求
        又会带着同一个决定过来，两条路径必须能平安相处。改成别的决定才冲突。
        """
        if decision not in ("approve", "deny", "always"):
            raise InvalidRequest(f"审批决定非法：{decision}")
        approval = self._store.get(call_id)
        if approval is None or approval.session_id != session_id:
            raise NotFound(f"未知的工具调用：{call_id}")
        if approval.status != "pending":
            if approval.decision == decision:
                return approval
            raise Conflict(f"调用 {call_id} 的审批已处理（{approval.status}），不能改成 {decision}")
        if decision == "always":
            self._store.grant(session_id, approval.name)
        status = "denied" if decision == "deny" else "approved"
        return self._store.set_status(call_id, status=status, decision=decision)  # type: ignore[return-value]

    def close_approval(self, call_id: str, *, session_id: str) -> None:
        """悬空的调用被收口（用户没管就发了新消息）时，把记录标成过期。"""
        approval = self._store.get(call_id)
        if approval is None or approval.session_id != session_id:
            return
        if approval.status == "pending":
            self._store.set_status(call_id, status="expired", decision=None)


# ---------- 插件 ----------


class Plugin(PluginBase):
    """tool.runtime 插件：提供 `tool_runtime` 与 `tool_provider` 能力。"""

    config_model = Config

    def __init__(self) -> None:
        self._ctx: Any = None
        self._conn: sqlite3.Connection | None = None
        self._runtime: ToolRuntime | None = None
        self._builtin: BuiltinTools | None = None

    async def setup(self, ctx: Any) -> None:
        self._ctx = ctx
        conn = ctx.storage.sqlite(name=ctx.config.db_name)
        try:
            migrate(conn, ctx.plugin_id, Path(__file__).parent / "migrations")
        except Exception:
            conn.close()
            raise
        self._conn = conn

        workspace = Path(ctx.data_dir) / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)

        self._builtin = BuiltinTools(
            enabled=list(ctx.config.enabled_builtin), fs=ctx.fs, logger=ctx.logger
        )
        ctx.capabilities.provide(TOOL_PROVIDER_CAPABILITY, self._builtin, priority=10)

        agent = getattr(getattr(ctx, "runtime", None), "config", None)
        agent = getattr(agent, "agent", None)
        effective = ctx.config
        if agent is not None:
            updates: dict[str, Any] = {}
            mode = getattr(agent, "approval_mode", None)
            if mode:
                updates["approval_mode"] = mode
            allow = getattr(agent, "auto_approve", None)
            if allow is not None:
                updates["auto_approve"] = list(allow)
            if updates:
                effective = ctx.config.model_copy(update=updates)
        self._runtime = ToolRuntime(
            config=effective,
            capabilities=ctx.capabilities,
            store=ApprovalStore(conn),
            # 设置页/输入框切换审批模式只改 agent 段，不会重载本插件；
            # 判定时现读，避免「选了全放行仍弹审批卡」。
            agent_config=lambda: getattr(
                getattr(getattr(ctx, "runtime", None), "config", None), "agent", None
            ),
        )
        ctx.capabilities.provide(TOOL_RUNTIME_CAPABILITY, self._runtime, priority=10)

    async def teardown(self) -> None:
        self._runtime = None
        self._builtin = None
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None


__all__ = ["ApprovalStore", "BuiltinTools", "Config", "Plugin", "ToolRuntime"]

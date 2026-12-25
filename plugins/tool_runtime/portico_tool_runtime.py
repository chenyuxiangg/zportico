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
import contextlib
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

from portico.kernel.access import ACCESS_CONTROL_CAPABILITY
from portico.kernel.errors import Conflict, InvalidRequest, NotFound
from portico.kernel.storage import migrate
from portico.kernel.tooling import (
    TOOL_PROVIDER_CAPABILITY,
    TOOL_RUNTIME_CAPABILITY,
    ApprovalDecision,
    HumanInput,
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

#: 提问通道的内置工具名。它走的是「等答案」而不是「等许可」，所以在判定里单开一路。
ASK_USER_TOOL = "ask_user"
#: 挂起的调用被新消息顶掉（悬空收口）时回填给模型的话。
EXPIRED_REASON = "这次工具调用没有等到确认就被新的消息顶掉了，已取消。"
DENIED_REASON = "用户拒绝了这次工具调用。"
#: 提问通道里没人能回答时（子 Agent 没有人工入口）回填给模型的话。
NO_ANSWER_REASON = "这条提问没有人能回答（子 Agent 没有人工确认入口），已取消。"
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
    #: 启用哪些内置工具（`now` / `echo` / `read_text_file` / `ask_user`）。
    enabled_builtin: list[str] = ["now", "echo", "read_text_file", "ask_user"]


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
    "ask_user": {
        "description": (
            "向用户提一个问题并等回答：可以给几个选项让用户点选，也可以只收自由文本。"
            "适合需要用户拍板或补充信息时用（选一个方案、确认改哪个文件）。"
            "答案会作为工具结果回给你。它问的是「你想要什么」，"
            "不要用它问「要不要执行」这种自己能定的事。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "要问的问题（正文）"},
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选的候选项，用户点选其一；不给就是自由文本回答",
                },
            },
            "required": ["question"],
            "additionalProperties": False,
        },
        "requires_approval": False,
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
        if name == "now":
            now = datetime.now().astimezone()
            return {"iso": now.isoformat(), "weekday": now.strftime("%A")}
        if name == "echo":
            return {"text": arguments.get("text", "")}
        if name == "read_text_file":
            return self._read_workspace_file(str(arguments.get("path") or ""))
        if name == "ask_user":
            return self._ask_user(arguments, context)
        raise KeyError(f"未知的内置工具：{name}")

    def _ask_user(self, arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        """提问的结果：把用户的答案原样带回给模型。

        答案由运行时注入（`human_answer`）：这条工具第一次执行时是「挂起等回答」，
        用户答完后恢复执行，运行时才拿得到答案。
        """
        question = str(arguments.get("question") or "").strip()
        if not question:
            raise ValueError("question 不能为空")
        answer = (context or {}).get("human_answer")
        if answer is None:
            raise ValueError("这条提问还没有拿到答案。")
        return {"question": question, "answer": str(answer)}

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


class HumanInputStore:
    """待用户回答的问题记录。与审批分表：问的是「你选哪个」，不是「准不准执行」。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def _row(self, row: sqlite3.Row) -> HumanInput:
        return HumanInput(
            input_id=row["input_id"],
            call_id=row["call_id"],
            session_id=row["session_id"],
            request_id=row["request_id"],
            name=row["name"],
            question=row["question"],
            options=json.loads(row["options_json"] or "[]"),
            status=row["status"],
            answer=row["answer"],
            created_at=row["created_at"],
            decided_at=row["decided_at"],
        )

    def get(self, input_id: str) -> HumanInput | None:
        row = self._conn.execute(
            "SELECT * FROM human_inputs WHERE input_id = ?", (input_id,)
        ).fetchone()
        return self._row(row) if row is not None else None

    def get_by_call(self, call_id: str) -> HumanInput | None:
        row = self._conn.execute(
            "SELECT * FROM human_inputs WHERE call_id = ? ORDER BY created_at DESC LIMIT 1",
            (call_id,),
        ).fetchone()
        return self._row(row) if row is not None else None

    def create(
        self,
        *,
        call_id: str,
        session_id: str,
        request_id: str,
        name: str,
        question: str,
        options: list[str],
        input_id: str,
    ) -> HumanInput:
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO human_inputs"
                " (input_id, call_id, session_id, request_id, name, question, options_json,"
                "  status, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                (
                    input_id,
                    call_id,
                    session_id,
                    request_id,
                    name,
                    question,
                    json.dumps(options, ensure_ascii=False),
                    utcnow_iso(),
                ),
            )
        found = self.get(input_id)
        if found is None:  # pragma: no cover - INSERT OR IGNORE 不会走到
            raise RuntimeError("提问记录写入失败")
        return found

    def set_status(
        self, input_id: str, *, status: str, answer: str | None = None
    ) -> HumanInput | None:
        with self._conn:
            self._conn.execute(
                "UPDATE human_inputs SET status = ?, answer = ?, decided_at = ? WHERE input_id = ?",
                (status, answer, utcnow_iso(), input_id),
            )
        return self.get(input_id)

    def list(
        self, *, session_id: str, status: str | None = None, limit: int = 100
    ) -> list[HumanInput]:
        sql = "SELECT * FROM human_inputs WHERE session_id = ?"
        params: list[Any] = [session_id]
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY created_at ASC LIMIT ?"
        params.append(limit)
        return [self._row(row) for row in self._conn.execute(sql, params).fetchall()]

    def list_all(self, *, status: str | None = None, limit: int = 100) -> list[HumanInput]:
        sql = "SELECT * FROM human_inputs"
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at ASC LIMIT ?"
        params.append(limit)
        return [self._row(row) for row in self._conn.execute(sql, params).fetchall()]

    def delete_for_session(self, session_id: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM human_inputs WHERE session_id = ?", (session_id,))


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
        project_policy: Callable[[], Any] | None = None,
        on_approval: Callable[[str, ToolApproval], None] | None = None,
        human_store: HumanInputStore | None = None,
        on_human_input: Callable[[str, HumanInput], None] | None = None,
    ) -> None:
        self._cfg = config
        self._caps = capabilities
        self._store = store
        #: 取「当前」agent 配置（设置页改完立即生效，不能只在 setup 时读一次）。
        self._agent_config = agent_config
        #: 取项目级沙箱覆盖的解析服务（能力 `project_policy`，由 api.v1 提供）。
        #: 现取而不是缓存：插件启停会让能力注册表变化。
        self._project_policy = project_policy
        #: 审批状态变化的观察者 `on_approval(kind, approval)`：`kind` 是
        #: `asked` / `decided`。api_v1 用它把审批写进会话日志（判据 9 的成对审计）。
        #: 同步调用，实现方不得 await；抛异常也不能影响审批本身。
        self._on_approval = on_approval
        #: 提问通道的存储与观察者：与审批分开，语义也不同（等答案 ≠ 等许可）。
        self._human_store = human_store
        self._on_human_input = on_human_input

    def _announce(self, kind: str, approval: ToolApproval | None) -> None:
        """通知审批状态变化；观察者出错只记日志，不影响审批语义。"""
        hook = self._on_approval
        if hook is None or approval is None:
            return
        try:
            hook(kind, approval)
        except Exception as exc:  # noqa: BLE001 - 审计失败不能反过来搞坏审批
            LOGGER.warning("审批事件通知失败（%s/%s）：%s", kind, approval.call_id, exc)

    def _announce_human_input(self, kind: str, record: HumanInput | None) -> None:
        """通知提问状态变化；观察者出错只记日志，不影响提问本身。"""
        hook = self._on_human_input
        if hook is None or record is None:
            return
        try:
            hook(kind, record)
        except Exception as exc:  # noqa: BLE001 - 审计失败不能反过来搞坏提问
            LOGGER.warning("提问事件通知失败（%s/%s）：%s", kind, record.call_id, exc)

    def _approval_policy(self, session_id: str = "") -> tuple[str, list[str]]:
        """审批策略：项目覆盖 > agent 段当前值 > 插件配置。

        项目覆盖由 api.v1 的 `project_policy` 能力给出（没有这个能力就跳过，
        行为与加项目级配置之前一致）。这是我唯一应该「更严」的地方：
        项目不能把审批放宽，`effective_policy` 已经保证过。
        """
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
        if session_id:
            policy = self._project_approval_policy(session_id)
            if policy.get("approval_mode"):
                mode = policy["approval_mode"]
            if policy.get("auto_approve") is not None:
                allowed = list(policy["auto_approve"])
        return mode, allowed

    def _project_approval_policy(self, session_id: str) -> dict[str, Any]:
        """会话所属项目的审批覆盖；拿不到能力 / 出错都当作「没有覆盖」。"""
        getter = self._project_policy
        if getter is None:
            return {}
        try:
            service = getter()
            if service is None:
                return {}
            return dict(service.session_approval_policy(session_id) or {})
        except Exception as exc:  # noqa: BLE001 - 覆盖解析失败不能把审批搞崩
            LOGGER.warning("解析项目审批覆盖失败（%s）：%s", session_id, exc)
            return {}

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

    def _access(self) -> Any:
        return self._caps.get(ACCESS_CONTROL_CAPABILITY)

    def list_tools(self, session_id: str | None = None) -> list[ToolSpec]:
        specs = sorted(self.registry().values(), key=lambda s: s.name)
        access = self._access()
        if access is None or not session_id:
            return specs
        try:
            return access.filter_tools(session_id, specs)
        except Exception as exc:  # noqa: BLE001 - 授权解析失败按 fail-closed 处理
            LOGGER.warning("按会话过滤工具失败（%s）：%s", session_id, exc)
            return []

    def resolve(self, name: str) -> ToolSpec | None:
        return self.registry().get(name)

    def _provider_for(self, spec: ToolSpec) -> Any | None:
        for provider in self._providers():
            if getattr(provider, "plugin_id", "") == spec.provider:
                return provider
        return None

    # ----- 判定 -----

    def _needs_approval(self, spec: ToolSpec, session_id: str, requested: bool) -> bool:
        mode, auto_approve = self._approval_policy(session_id)
        if self._store.has_grant(session_id, spec.name):
            return False
        # 用户拍板（2026-12-23）：「全放行」就是全放行。
        # 早前这里让工作令牌的高风险工具（bash / job_start）**先于**模式判定强制挂起，
        # 结果是界面上选了「全放行」仍被逐个问——用户把这个当成 bug 报上来了。
        # 现在 auto/never 直接放行，不再问访问控制服务：`requires_approval` 是部署方
        # 加的**额外摩擦**，不该反过来推翻用户显式选的模式。
        # 安全性不受影响：访问控制是「准不准用」（check_tool 拒绝即 PERMISSION_DENIED），
        # 审批只是「要不要问人」，两者不是一回事。
        if mode in ("auto", "never"):
            return False
        if mode == "partition":
            # 部分放行：白名单是用户显式给的放行清单（支持 `mcp__*` 通配），
            # 它比访问控制的额外摩擦更权威——写进白名单的 bash 就不该再问。
            return not any(fnmatch.fnmatch(spec.name, pattern) for pattern in auto_approve)
        access = self._access()
        if access is not None:
            try:
                if access.requires_approval(session_id, spec.name):
                    # manual / always 下，部署方点名的高风险工具一律问。
                    return True
            except Exception as exc:  # noqa: BLE001 - 授权服务坏了就按需要审批处理
                LOGGER.warning("读取工具审批策略失败（%s/%s）：%s", session_id, spec.name, exc)
                return True
        if mode == "always":
            return True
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

        access = self._access()
        if access is not None:
            try:
                decision = access.check_tool(session_id, call.name)
            except Exception as exc:  # noqa: BLE001 - 授权解析失败一律拒绝
                LOGGER.warning("工具授权解析失败（%s/%s）：%s", session_id, call.name, exc)
                decision = None
            if decision is not None and not decision.allowed:
                # 返回 execute：让管线拿到一条配对的 ToolOutcome，而不是悬空调用；
                # execute 会再次检查并给出结构化的 PERMISSION_DENIED。
                return ToolDecision(action="execute", reason=f"授权拒绝：{decision.reason}")

        if spec.name == ASK_USER_TOOL:
            return self._decide_human_input(call, session_id=session_id, request_id=request_id)

        if not self._needs_approval(spec, session_id, requested_approval):
            # 用户之前对本工具选了「本会话始终允许」时，后续并行调用直接执行；
            # 但旧的 pending approval 记录必须同步关闭，否则界面/轨迹会一直挂着。
            approval = self._store.get(call.call_id)
            if approval is not None and approval.status == "pending":
                decision = "always" if self._store.has_grant(session_id, spec.name) else "approve"
                self._store.set_status(call.call_id, status="approved", decision=decision)
            return ToolDecision(action="execute", reason="无需审批")

        approval = self._store.get(call.call_id)
        created = False
        if approval is None:
            approval = self._store.create(
                call_id=call.call_id,
                session_id=session_id,
                request_id=request_id,
                name=call.name,
                arguments=call.arguments,
            )
            created = approval is not None
        if approval.status == "pending":
            # 只在**首次**创建时记 asked：重复判定（同一轮重跑）不该产生多条
            # asked 而没有对应 decided，那会让审计配不成对（判据 9）。
            if created:
                self._announce("asked", approval)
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

    # ----- 提问通道 -----

    def _decide_human_input(
        self, call: ToolCall, *, session_id: str, request_id: str
    ) -> ToolDecision:
        """提问通道：等一个**答案**，而不是等「准不准执行」。

        第一次判定时建一条 pending 记录并挂起；用户回答后恢复执行，这次判定看到
        记录已是 answered，就放行执行，答案由 execute 注入给工具。
        """
        store = self._human_store
        if store is None:  # pragma: no cover - 插件装配时一定会建
            return ToolDecision(action="execute", reason="提问通道不可用")
        record = store.get_by_call(call.call_id)
        if record is not None:
            if record.status == "answered":
                return ToolDecision(
                    action="execute", reason="用户已回答", human_input=record
                )
            return ToolDecision(
                action="execute", reason=f"提问已{record.status}", human_input=record
            )
        question = str(call.arguments.get("question") or "").strip()
        if not question:
            # 问题本身是空的：让 execute 去报参数错，不要挂起等一个不会来的答案。
            return ToolDecision(action="execute", reason="question 为空")
        options = [str(item) for item in (call.arguments.get("options") or []) if str(item).strip()]
        record = store.create(
            call_id=call.call_id,
            session_id=session_id,
            request_id=request_id,
            name=call.name,
            question=question,
            options=options,
            input_id=f"hi_{call.call_id}",
        )
        self._announce_human_input("asked", record)
        return ToolDecision(action="suspend", reason="等用户回答", human_input=record)

    def answer_human_input(self, input_id: str, *, session_id: str, answer: str) -> HumanInput:
        """记录用户的答案。同一个答案重复提交是幂等的，改成别的答案则冲突。"""
        store = self._human_store
        if store is None:
            raise NotFound("提问通道不可用")
        record = store.get(input_id)
        if record is None or record.session_id != session_id:
            raise NotFound(f"未知的提问：{input_id}")
        if record.status == "answered":
            if record.answer == answer:
                return record
            raise Conflict(f"提问 {input_id} 已回答（{record.answer}），不能改成 {answer}")
        if record.status != "pending":
            raise Conflict(f"提问 {input_id} 已处理（{record.status}），不能改答案")
        updated = store.set_status(input_id, status="answered", answer=answer)
        self._announce_human_input("decided", updated)
        return updated  # type: ignore[return-value]

    def deny_human_input(self, call_id: str, *, session_id: str) -> None:
        """没有人能回答这条提问时（子 Agent 没有人工入口），把它收成 denied。"""
        store = self._human_store
        if store is None:
            return
        record = store.get_by_call(call_id)
        if record is None or record.session_id != session_id:
            return
        if record.status != "pending":
            return
        updated = store.set_status(record.input_id, status="denied", answer=None)
        self._announce_human_input("decided", updated)

    def list_human_inputs(
        self, *, session_id: str, status: str | None = None
    ) -> list[HumanInput]:
        store = self._human_store
        if store is None:
            return []
        return store.list(session_id=session_id, status=status)

    def list_all_human_inputs(self, *, status: str | None = None) -> list[HumanInput]:
        store = self._human_store
        if store is None:
            return []
        return store.list_all(status=status)

    def resume_call(self, call_id: str, *, session_id: str, decision: str) -> None:
        """恢复一个挂起的调用：审批走审批表，提问走提问表。"""
        store = self._human_store
        if store is not None:
            record = store.get_by_call(call_id)
            if record is not None:
                if record.status != "answered":
                    if record.status == "expired":
                        raise Conflict(
                            f"提问 {record.input_id} 已经被新的消息顶掉（已取消），"
                            "不能再恢复；需要的话重新问一次。"
                        )
                    raise InvalidRequest(f"提问 {record.input_id} 还没有回答")
                return
        self.decide_approval(call_id, session_id=session_id, decision=decision)  # type: ignore[arg-type]

    # ----- 执行 -----

    def _approval_block(self, call: ToolCall, *, session_id: str) -> ToolOutcome | None:
        """审批结果 fail-closed 判定（判据 10）：不能确定「已批准」就不可用。

        只有 `status == "approved"` 且属于**本会话**的审批记录才放行；其余一律
        拦下，且区分「用户拒绝」与「审批不可用」两种码：

        * `denied` → `APPROVAL_REJECTED`（用户明确说不）；
        * 记录缺失 / 属于别的会话 / 状态不明 / 决定值不合规 / 查询抛异常 /
          `expired`（用户没管就作废）→ `APPROVAL_UNAVAILABLE`。

        为什么缺失也算不可用而不是「没要求审批」：调用方只在管线判定为
        `suspend` 之后才会带着同一个 call_id 走到这里，此时期望存在一条审批
        记录。查不到说明记录丢了、被清了、或跨会话串了——任何一种都不能让
        工具真的执行（fail-closed），否则「审批」就成了摆设。
        """
        try:
            approval = self._store.get(call.call_id)
        except Exception as exc:  # noqa: BLE001 - 查询异常也必须 fail-closed
            LOGGER.warning("查询审批记录失败（%s），按不可用处理：%s", call.call_id, exc)
            return self._unavailable(call, "审批记录查询失败，无法确认是否已批准。")
        if approval is None:
            return self._unavailable(call, "找不到这次调用的审批记录，无法确认是否已批准。")
        if approval.session_id != session_id:
            return self._unavailable(call, "这次调用的审批记录不属于本会话，无法确认是否已批准。")
        if approval.status == "denied":
            return ToolOutcome(
                call_id=call.call_id,
                name=call.name,
                status="denied",
                output=DENIED_REASON,
                error=ToolFailure(
                    name=call.name, code="APPROVAL_REJECTED", reason=DENIED_REASON
                ),
            )
        if approval.status == "expired":
            return self._unavailable(call, EXPIRED_REASON)
        if approval.status == "approved":
            # 决定值必须合规：状态说批准、决定却是别的值，说明记录被写坏了。
            if approval.decision not in (None, "approve", "always"):
                return self._unavailable(
                    call, f"审批决定不合规（{approval.decision}），按不可用处理。"
                )
            return None
        # 其余状态（pending 走到这里说明判定逻辑串了、未知状态）一律不可用。
        return self._unavailable(call, f"审批状态不明（{approval.status}），按不可用处理。")

    @staticmethod
    def _unavailable(call: ToolCall, reason: str) -> ToolOutcome:
        """审批不可用：模型拿到一条配对的结果，历史不会留悬空的 tool_calls。"""
        return ToolOutcome(
            call_id=call.call_id,
            name=call.name,
            status="denied",
            output=reason,
            error=ToolFailure(name=call.name, code="APPROVAL_UNAVAILABLE", reason=reason),
        )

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

        access = self._access()
        if access is not None:
            try:
                authz = access.check_tool(session_id, call.name)
            except Exception as exc:  # noqa: BLE001 - 授权解析失败 fail-closed
                LOGGER.warning("工具授权解析失败（%s/%s）：%s", session_id, call.name, exc)
                return ToolOutcome(
                    call_id=call.call_id,
                    name=call.name,
                    status="denied",
                    output=f"工具授权服务不可用，已拒绝执行：{call.name}",
                    error=ToolFailure(
                        name=call.name,
                        code="PERMISSION_DENIED",
                        reason="授权服务不可用",
                    ),
                )
            if authz is not None and not authz.allowed:
                with contextlib.suppress(Exception):
                    access.audit_decision(
                        session_id,
                        resource_type="tool",
                        resource=call.name,
                        action="execute",
                        decision=authz,
                        call_id=call.call_id,
                    )
                return ToolOutcome(
                    call_id=call.call_id,
                    name=call.name,
                    status="denied",
                    output=f"未授权的工具调用：{call.name}。{authz.reason}",
                    error=ToolFailure(
                        name=call.name,
                        code="PERMISSION_DENIED",
                        reason=authz.reason,
                    ),
                    meta={"authz": authz.as_meta()},
                )

        # 判据 10 的 fail-closed 只对**走过审批**的调用生效：没要求审批的工具
        # 本来就没有审批记录，把「查不到记录」当不可用会把所有工具都拦死。
        # 调用方（管线）把「这次是否被判定为需要审批」显式传进来。
        approval_required = bool((context or {}).get("approval_required"))
        if approval_required or self._store.get(call.call_id) is not None:
            block = self._approval_block(call, session_id=session_id)
            if block is not None:
                return block

        # 提问通道：没拿到答案就不能「执行」——否则模型会拿到一条空结果，
        # 以为用户没理它，然后自己瞎猜一个答案。
        human_answer: str | None = None
        if spec.name == ASK_USER_TOOL:
            record = self._human_store.get_by_call(call.call_id) if self._human_store else None
            if record is None:
                return ToolOutcome(
                    call_id=call.call_id,
                    name=call.name,
                    status="denied",
                    output="找不到这次提问的记录，无法确认用户是否已经回答。",
                    error=ToolFailure(
                        name=call.name,
                        code="APPROVAL_UNAVAILABLE",
                        reason="找不到这次提问的记录。",
                    ),
                )
            if record.status != "answered":
                reason = (
                    NO_ANSWER_REASON if record.status == "denied" else EXPIRED_REASON
                )
                return ToolOutcome(
                    call_id=call.call_id,
                    name=call.name,
                    status="denied",
                    output=reason,
                    error=ToolFailure(
                        name=call.name, code="APPROVAL_UNAVAILABLE", reason=reason
                    ),
                )
            human_answer = record.answer or ""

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
        if human_answer is not None:
            call_context["human_answer"] = human_answer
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
        decided = self._store.set_status(call_id, status=status, decision=decision)
        # 用户决定落库后立刻通知：日志里 asked 与 decided 必须成对（判据 9）。
        self._announce("decided", decided)
        return decided  # type: ignore[return-value]

    def close_approval(self, call_id: str, *, session_id: str) -> None:
        """悬空的调用被收口（用户没管就发了新消息）时，把背后的等待标成过期。

        同一条 `call_id` 背后可能是审批，也可能是提问（`ask_user`），两条通道的
        记录分表存：只关审批那一半，界面上会继续挂着一条早就作废的提问，用户还能
        答它、并触发一次对已收口调用的恢复。
        """
        approval = self._store.get(call_id)
        if (
            approval is not None
            and approval.session_id == session_id
            and approval.status == "pending"
        ):
            expired = self._store.set_status(call_id, status="expired", decision=None)
            # 过期也是「这次审批有结论了」：记 decided，与 asked 成对（判据 9）。
            self._announce("decided", expired)
        store = self._human_store
        if store is None:
            return
        record = store.get_by_call(call_id)
        if (
            record is not None
            and record.session_id == session_id
            and record.status == "pending"
        ):
            closed = store.set_status(record.input_id, status="expired", answer=None)
            # 提问也补 decided，与 asked 成对（判据 9 对两条通道都成立）。
            self._announce_human_input("decided", closed)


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
            # 提问通道：与审批分表分事件，语义不同（等答案 ≠ 等许可）。
            human_store=HumanInputStore(conn),
            # 设置页/输入框切换审批模式只改 agent 段，不会重载本插件；
            # 判定时现读，避免「选了全放行仍弹审批卡」。
            agent_config=lambda: getattr(
                getattr(getattr(ctx, "runtime", None), "config", None), "agent", None
            ),
            # 项目级覆盖同理：按住话现取能力，没有 api.v1 时返回 None（全继承全局）。
            project_policy=lambda: ctx.capabilities.get("project_policy"),
            # 审批状态变化要能进会话日志（判据 9 的成对审计）：事件总线在这里
            # 拿到，运行时本身不依赖内核事件类型。
            on_approval=self._publish_approval,
            on_human_input=self._publish_human_input,
        )
        ctx.capabilities.provide(TOOL_RUNTIME_CAPABILITY, self._runtime, priority=10)

    def _publish_human_input(self, kind: str, record: Any) -> None:
        """把提问状态变化交给观察者（api_v1 写进会话日志）。

        与审批同一个钩子、不同事件名：审计侧据此写 `question/asked` 与
        `question/decided` 两条成对记录，审批的配对不受影响。
        """
        ctx = self._ctx
        handler = None
        if ctx is not None:
            registry = getattr(getattr(ctx, "runtime", None), "approval_audit", None)
            if registry is not None:
                handler = registry
        if handler is None:
            return
        event_name = "tool.human_input_asked" if kind == "asked" else "human_input.decided"
        handler(event_name, record)

    def _publish_approval(self, kind: str, approval: Any) -> None:
        """把审批状态变化交给观察者（api_v1 负责写进会话日志，判据 9）。

        这里只转发事实，不决定日志写不写、写什么。走的是**同步调用链**而不是
        异步事件总线：审批状态必须在 `decide()` / `decide_approval()` 返回之前
        就落进日志，否则「asked 与 decided 成对」会出现时序窗口——挂起刚建立、
        日志里还没有 asked，配对检查就会漏判。
        """
        ctx = self._ctx
        handler = None
        if ctx is not None:
            # api.v1 在 setup 里把自己注册成审计观察者：审批发生在运行时，
            # 但日志属于会话库，两边通过这个可选钩子连接，避免硬依赖。
            registry = getattr(getattr(ctx, "runtime", None), "approval_audit", None)
            if registry is not None:
                handler = registry
        if handler is None:
            return
        event_name = "tool.approval_asked" if kind == "asked" else "approval.decided"
        handler(event_name, approval)

    async def teardown(self) -> None:
        self._runtime = None
        self._builtin = None
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None


__all__ = [
    "ApprovalStore",
    "BuiltinTools",
    "Config",
    "HumanInputStore",
    "Plugin",
    "ToolRuntime",
]

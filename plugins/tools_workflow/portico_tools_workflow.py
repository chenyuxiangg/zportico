"""tools.workflow：声明式 steps 或受限 JS 编排。

JS 脚本里的 `agent(prompt)` 只能调用只读子 agent；禁止 graph/写工具。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from portico.kernel.prompt import build_prompt_plan
from portico.kernel.sandbox import secret_mask_paths
from portico.kernel.tooling import ToolResult, ToolSpec
from portico.kernel.types import (
    CanonicalRequest,
    ContentPart,
    Item,
    RequestContext,
    SamplingParams,
    ToolDef,
)
from portico.sdk import PluginBase

try:
    from tools_code_linux import build_bwrap_argv, find_bwrap, in_container
except ImportError:  # pragma: no cover
    build_bwrap_argv = None  # type: ignore[assignment]
    find_bwrap = None  # type: ignore[assignment]

    def in_container() -> bool:  # type: ignore[misc]
        return False

PLUGIN_ID = "tools.workflow"
READONLY_TOOLS = ("read", "glob", "grep")


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timeout_s: float = 300.0
    max_steps: int = 12
    #: 没有 bwrap 时，必须显式接受风险才允许直接跑 Node。
    allow_unsandboxed_script: bool = False
    #: auto 优先 bwrap；none 直接 Node（仍需 allow_unsandboxed_script=true）。
    sandbox: str = "auto"
    node_bin: str = ""


class WorkflowProvider:
    plugin_id = PLUGIN_ID

    def __init__(
        self,
        config: Config,
        runtime: Any,
        *,
        mask_paths: Sequence[str] = (),
        optional_mask_paths: Sequence[str] = (),
    ) -> None:
        self._cfg = config
        self._runtime = runtime
        # workflow 的 JS 沙箱与 tools.code 用同一套遮蔽清单。
        self._mask_paths = list(mask_paths)
        self._optional_mask_paths = list(optional_mask_paths)

    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="workflow",
                description=(
                    "Run a workflow. Pass declarative steps (each an independent read-only subagent) "
                    "or a restricted JS script whose agent(prompt) calls read-only subagents."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "steps": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "prompt": {"type": "string"},
                                    "model": {"type": "string"},
                                },
                                "required": ["id", "prompt"],
                                "additionalProperties": False,
                            },
                        },
                        "script": {"type": "string"},
                    },
                    "required": [],
                    "anyOf": [{"required": ["steps"]}, {"required": ["script"]}],
                    "additionalProperties": False,
                },
                requires_approval=True,
                timeout_s=self._cfg.timeout_s,
                provider=PLUGIN_ID,
            )
        ]

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        if name != "workflow":
            raise KeyError(f"未知 workflow 工具：{name}")
        if str(arguments.get("script") or "").strip():
            return await self._run_script(arguments, context)
        return await self._run_steps(arguments, context)

    def _tool_defs(self, session_id: str = "") -> list[ToolDef]:
        tool_runtime = self._runtime.capabilities.require("tool_runtime")
        try:
            candidates = tool_runtime.list_tools(session_id)
        except TypeError:  # 兼容无参 list_tools 的外部运行时
            candidates = tool_runtime.list_tools()
        available = {spec.name: spec for spec in candidates}
        return [
            ToolDef(
                name=spec.name,
                description=spec.description,
                parameters=spec.parameters,
                requires_approval=False,
                vendor={"provider": spec.provider},
            )
            for name in READONLY_TOOLS
            if (spec := available.get(name)) is not None
        ]

    async def _child(self, prompt: str, *, workspace: str | None, session_id: str) -> str:
        tool_defs = self._tool_defs(session_id)
        child_id = f"wf_{uuid4().hex[:10]}"
        plan = build_prompt_plan(
            workspace=workspace,
            tools=[t.name for t in tool_defs],
            approval_mode=str(
                getattr(
                    getattr(getattr(self._runtime, "config", None), "agent", None),
                    "approval_mode",
                    "manual",
                )
            ),
            # workflow 子请求只带只读工具，不需要审批文案。
            approval_tools=[],
        )
        req = CanonicalRequest(
            id=child_id,
            trace_id=child_id,
            conversation_id=f"{session_id}/workflow/{child_id}",
            model="",
            items=[
                *plan.context_items,
                Item(type="message", role="user", content=[ContentPart(type="text", text=prompt)]),
            ],
            tools=tool_defs,
            params=SamplingParams(),
            stream=True,
            metadata={"workspace": workspace, "workflow": True} if workspace else {"workflow": True},
            system_blocks=plan.system_blocks,
        )
        rc = RequestContext(
            request_id=child_id,
            trace_id=child_id,
            conversation_id=req.conversation_id,
            client="workflow",
            endpoint="workflow",
        )
        chunks: list[str] = []
        async for event in self._runtime.stream_chat(req, rc):
            if event.type == "text.delta" and event.text:
                chunks.append(event.text)
            elif event.type == "error":
                raise ValueError(event.message or "workflow agent 失败")
        return "".join(chunks).strip()

    async def _run_steps(self, arguments: dict[str, Any], context: Any = None) -> Any:
        steps = arguments.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError("steps 必须是非空数组")
        if len(steps) > self._cfg.max_steps:
            raise ValueError(f"workflow 最多 {self._cfg.max_steps} 步")
        ctx = context or {}
        workspace = str(ctx.get("workspace") or "") or None
        session_id = str(ctx.get("session_id") or "")
        outputs: list[dict[str, Any]] = []
        async with asyncio.timeout(self._cfg.timeout_s):
            for raw in steps:
                if not isinstance(raw, dict):
                    raise ValueError("step 必须是对象")
                step_id = str(raw.get("id") or "").strip()
                prompt = str(raw.get("prompt") or "").strip()
                if not step_id or not prompt:
                    raise ValueError("每个 step 需要 id 和 prompt")
                outputs.append(
                    {
                        "id": step_id,
                        "output": await self._child(prompt, workspace=workspace, session_id=session_id),
                    }
                )
        return ToolResult(
            value=json.dumps({"steps": outputs}, ensure_ascii=False),
            meta={"steps": outputs, "count": len(outputs)},
        )

    async def _run_script(self, arguments: dict[str, Any], context: Any = None) -> Any:
        script = str(arguments.get("script") or "")
        if not script.strip():
            raise ValueError("script 不能为空")
        ctx = context or {}
        workspace = str(ctx.get("workspace") or "") or None
        session_id = str(ctx.get("session_id") or "")
        node = self._cfg.node_bin or shutil.which("node")
        if not node:
            raise ValueError("workflow JS 需要 Node，但当前环境没有 node")
        runner = str(Path(__file__).with_name("runner.mjs"))
        argv = [node, runner]
        sandbox = "none"
        if (
            self._cfg.sandbox != "none"
            and sys.platform.startswith("linux")
            and find_bwrap is not None
            and build_bwrap_argv is not None
        ):
            bwrap = find_bwrap("")
            if bwrap is not None:
                env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": str(workspace or "/tmp"),
                }
                argv = build_bwrap_argv(
                    bwrap=bwrap,
                    workspace=Path(workspace or "/tmp"),
                    command=f"{shlex.quote(node)} {shlex.quote(runner)}",
                    env=env,
                    mask_paths=self._mask_paths,
                    optional_mask_paths=self._optional_mask_paths,
                    bash="/bin/bash",
                    mount_proc=not in_container(),
                )
                sandbox = "bwrap"
        if sandbox == "none" and not self._cfg.allow_unsandboxed_script:
            raise ValueError(
                "workflow JS 沙箱不可用；默认拒绝直接执行。"
                "如部署方明确接受风险，设置 tools.workflow.allow_unsandboxed_script=true。"
            )
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(workspace) if workspace else None,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write((json.dumps({"type": "start", "script": script}) + "\n").encode())
        await proc.stdin.drain()

        logs: list[str] = []
        try:
            async with asyncio.timeout(self._cfg.timeout_s):
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        stderr = (await proc.stderr.read()).decode(errors="replace")
                        raise ValueError(f"workflow JS 提前退出：{stderr[-1000:]}")
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if msg.get("type") == "agent":
                        try:
                            result = await self._child(
                                str(msg.get("prompt") or ""),
                                workspace=workspace,
                                session_id=session_id,
                            )
                            reply = {"type": "result", "id": msg.get("id"), "output": result}
                        except Exception as exc:  # noqa: BLE001
                            reply = {"type": "result", "id": msg.get("id"), "error": str(exc)}
                        proc.stdin.write((json.dumps(reply) + "\n").encode())
                        await proc.stdin.drain()
                    elif msg.get("type") == "log":
                        logs.append(str(msg.get("message") or ""))
                    elif msg.get("type") == "done":
                        return ToolResult(
                            value=json.dumps({"result": msg.get("result"), "logs": logs}, ensure_ascii=False),
                            meta={"sandbox": sandbox, "logs": logs, "result": msg.get("result")},
                        )
                    elif msg.get("type") == "error":
                        raise ValueError(str(msg.get("message") or "workflow JS 失败"))
        except TimeoutError:
            raise ValueError(f"workflow JS 超过 {self._cfg.timeout_s:g} 秒") from None
        finally:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, 9)
            with contextlib.suppress(BaseException):
                await proc.wait()


class Plugin(PluginBase):
    config_model = Config

    def __init__(self) -> None:
        self._provider: WorkflowProvider | None = None

    async def setup(self, ctx: Any) -> None:
        kernel_config = getattr(ctx.runtime, "config", None)
        if kernel_config is None:
            required_masks: list[str] = []
            optional_masks: list[str] = []
        else:
            required_paths, optional_paths = secret_mask_paths(kernel_config)
            required_masks = [str(path) for path in required_paths]
            optional_masks = [str(path) for path in optional_paths]
        self._provider = WorkflowProvider(
            ctx.config,
            ctx.runtime,
            mask_paths=required_masks,
            optional_mask_paths=optional_masks,
        )
        ctx.capabilities.provide("tool_provider", self._provider, priority=47)

    async def teardown(self) -> None:
        self._provider = None


__all__ = ["Config", "Plugin", "WorkflowProvider"]

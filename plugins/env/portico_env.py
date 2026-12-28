"""`env` 插件：把项目共享环境区暴露成 `env_status` / `env_step` / `env_repair`。

边界（docs/shared-env.md §11）：

- 内核 `portico.kernel.envs` 负责布局/代际/锁/计划；
- api.v1 提供 `project_env` 能力（会话 → 项目 → 环境区、构建编排、审计落库）；
- 本插件只做两件事：给模型三个工具 + 提供**沙箱内的命令执行器**。

命令执行器复用内核 `build_bwrap_argv`（与 tools.code / tools.jobs 同一份逻辑）：
根只读、/tmp tmpfs、环境区与 worktree 可写、敏感路径遮蔽、网络跟随项目策略。
macOS / 没有 bwrap 时退化为直接执行（与 tools.code 的 `bash_sandbox=none` 同义，
构建命令来自仓库清单，风险与 `bash` 工具一致）。
"""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from portico.kernel.sandbox import secret_mask_paths
from portico.kernel.sandbox_exec import build_bwrap_argv, find_bwrap
from portico.kernel.tooling import ToolResult, ToolSpec
from portico.sdk.plugin import PluginBase

PLUGIN_ID = "tools.env"
LOGGER = logging.getLogger("portico.plugin.env")

MAX_OUTPUT = 12000


class Config(BaseModel):
    """插件配置：沙箱执行器。"""

    bwrap_bin: str = ""
    #: 找不到 bwrap 时是否允许直接执行（macOS 或部署方显式接受）。
    allow_unsandboxed: bool = True


class SandboxRunner:
    """同步 runner：在锁内被 `service.build` 调用，本身跑在 asyncio.to_thread 里。"""

    def __init__(
        self,
        *,
        bwrap_bin: str,
        sandbox_mode: str,
        network_default: bool,
        mask_paths: list[str],
        optional_mask_paths: list[str],
        allow_unsandboxed: bool = True,
    ) -> None:
        self._bwrap_bin = bwrap_bin
        self._sandbox_mode = sandbox_mode
        self._allow_unsandboxed = allow_unsandboxed
        self._network_default = network_default
        self._mask_paths = mask_paths
        self._optional = optional_mask_paths

    def _argv(self, command: str, *, cwd: Path, env: dict[str, str], extra_write: list[Path], network: bool) -> list[str]:
        bash = "/bin/bash"
        argv = [bash, "--noprofile", "--norc", "-c", command]
        if not sys.platform.startswith("linux") or self._sandbox_mode == "none":
            return argv
        bwrap = find_bwrap(self._bwrap_bin)
        if bwrap is None:
            if not self._allow_unsandboxed:
                raise RuntimeError("找不到 bwrap，且 tools.env.allow_unsandboxed=false")
            return argv
        return build_bwrap_argv(
            bwrap=bwrap,
            workspace=cwd,
            command=command,
            env=env,
            mask_paths=self._mask_paths,
            optional_mask_paths=self._optional,
            extra_write_roots=[str(item) for item in extra_write],
            bash=bash,
            allow_network=network,
        )

    def __call__(
        self,
        command: str,
        *,
        cwd: Path,
        env: dict[str, str],
        extra_write: list[Path] | None = None,
        network: bool | None = None,
        timeout_s: float = 900.0,
    ) -> tuple[int, str]:
        root = Path(cwd)
        root.mkdir(parents=True, exist_ok=True)
        env = dict(env)
        env.setdefault("HOME", str(root))
        env.setdefault("TMPDIR", str(root / ".tmp"))
        Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
        allow_network = self._network_default if network is None else bool(network)
        argv = self._argv(
            command,
            cwd=root,
            env=env,
            extra_write=list(extra_write or []),
            network=allow_network,
        )
        try:
            proc = subprocess.run(
                argv,
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return 124, f"命令超时（{timeout_s:.0f}s）：{command}"
        except OSError as exc:
            return 127, f"无法启动命令：{exc}"
        output = proc.stdout or ""
        if len(output) > MAX_OUTPUT:
            output = output[: MAX_OUTPUT // 2] + "\n…[truncated]…\n" + output[-MAX_OUTPUT // 2 :]
        return proc.returncode, output


class EnvProvider:
    """tool_provider：三个工具 + 构建编排。"""

    def __init__(self, *, capability: Any, kernel_config: Any, cfg: Config) -> None:
        self._capability = capability
        self._config = kernel_config
        self._cfg = cfg

    # ---------- 工具声明 ----------

    def tools(self) -> list[ToolSpec]:
        agent = getattr(self._config, "agent", None)
        approval = bool(getattr(agent, "env_step_requires_approval", False))
        return [
            ToolSpec(
                name="env_status",
                description=(
                    "Show this project's shared environment: root, toolchains, ready/pending steps, "
                    "links and health issues. Read-only."
                ),
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                timeout_s=15.0,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="env_step",
                description=(
                    "Build one (or all pending) shared-environment step(s) under a lock: creates a new "
                    "generation, runs the manifest command in the sandbox, smoke-tests it and switches "
                    "`current`; only the calling session is re-pointed. Use this instead of installing "
                    "packages by hand."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "step name, e.g. python:deps"},
                        "force": {"type": "boolean", "default": False},
                    },
                    "additionalProperties": False,
                },
                requires_approval=approval,
                timeout_s=1800.0,
                max_output_chars=MAX_OUTPUT,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="env_repair",
                description=(
                    "Rebuild the shared environment from the manifest (force new generation). Use when "
                    "env_status reports a broken link or a stale generation."
                ),
                parameters={
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "additionalProperties": False,
                },
                requires_approval=approval,
                timeout_s=1800.0,
                max_output_chars=MAX_OUTPUT,
                provider=PLUGIN_ID,
            ),
        ]

    # ---------- 执行 ----------

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        ctx = context or {}
        session_id = str(ctx.get("session_id") or "")
        if not session_id:
            raise ValueError("env 工具需要 session_id")
        capability = self._capability() if callable(self._capability) else self._capability
        if capability is None:
            raise ValueError("共享环境不可用：api.v1 没有提供 project_env 能力")
        if name == "env_status":
            return self._status(capability, session_id)
        if name in ("env_step", "env_repair"):
            force = name == "env_repair" or bool(arguments.get("force"))
            return await self._step(capability, session_id, arguments, force=force)
        raise ValueError(f"未知的 env 工具：{name}")

    def _status(self, capability: Any, session_id: str) -> ToolResult:
        status = capability.status(session_id) or {}
        data = capability.session_env(session_id) or {}
        if not status.get("enabled", True) and not data:
            return ToolResult(value=f"共享环境未启用：{status.get('error') or status.get('reason') or 'env_mode=off'}")
        steps = status.get("steps") or data.get("steps") or []
        lines = [
            f"root: {status.get('root') or data.get('root')}",
            f"mode: {status.get('mode') or data.get('mode')}",
            f"toolchains: {status.get('toolchains') or data.get('toolchains')}",
        ]
        for step in steps:
            mark = "ready" if step.get("ready") else "pending"
            gen = f" ({step.get('generation')})" if step.get("generation") else ""
            lines.append(f"- {step.get('name')}: {mark}{gen}")
        issues = status.get("issues") or []
        warnings = status.get("warnings") or data.get("warnings") or []
        if issues:
            lines.append("issues:")
            lines.extend(f"  - {item}" for item in issues)
        if warnings:
            lines.append("warnings:")
            lines.extend(f"  - {item}" for item in warnings)
        return ToolResult(value="\n".join(lines), meta={"env": {**data, "status": status}})

    async def _step(
        self, capability: Any, session_id: str, arguments: dict[str, Any], *, force: bool
    ) -> ToolResult:
        data = capability.session_env(session_id) or {}
        steps = [item for item in (data.get("steps") or []) if item.get("name")]
        if not steps:
            return ToolResult(value="这个会话没有声明任何环境步骤（不是项目会话，或清单为空）。")
        requested = str(arguments.get("name") or "").strip()
        if requested:
            targets = [requested]
        else:
            targets = [item["name"] for item in steps if not item.get("ready")]
            if not targets:
                return ToolResult(value="共享环境已全部就绪，无需安装。")
        runner = self._runner(session_id)
        results = []
        for step_name in targets:
            result = await capability.build_step(
                session_id, step_name, runner, force=force
            )
            results.append(result)
            if not result.get("ok"):
                break
        lines: list[str] = []
        for result in results:
            if result.get("ok"):
                lines.append(
                    f"✓ {result.get('step')} → {result.get('generation')} "
                    f"（{result.get('duration_ms', 0)}ms）"
                )
                tail = str(result.get("output") or "").strip()
                if tail:
                    lines.append(tail[-1500:])
            else:
                lines.append(f"✗ {result.get('step')}: {result.get('error')}")
                tail = str(result.get("output") or "").strip()
                if tail:
                    lines.append(tail[-3000:])
        return ToolResult(
            value="\n".join(lines),
            meta={"results": results, "env": capability.session_env(session_id) or {}},
        )

    # ---------- 执行器 ----------

    def make_runner(self) -> SandboxRunner:
        """给 api.v1 的后台预构建用：执行器与 env_step 完全同一套沙箱参数。"""
        return self._runner("")


    def _runner(self, session_id: str) -> SandboxRunner:
        agent = getattr(self._config, "agent", None)
        required, optional = secret_mask_paths(self._config)
        network = bool(getattr(agent, "sandbox_network", True))
        mode = str(getattr(agent, "bash_sandbox", "auto") or "auto")
        return SandboxRunner(
            bwrap_bin=self._cfg.bwrap_bin,
            sandbox_mode=mode,
            network_default=network,
            mask_paths=[str(item) for item in required],
            optional_mask_paths=[str(item) for item in optional],
            allow_unsandboxed=bool(self._cfg.allow_unsandboxed),
        )


class Plugin(PluginBase):
    """env 插件入口。"""

    config_model = Config

    def __init__(self) -> None:
        self._provider: EnvProvider | None = None

    async def setup(self, ctx: Any) -> None:
        kernel_config = getattr(ctx.runtime, "config", None)
        capability_getter = lambda: ctx.capabilities.get("project_env")  # noqa: E731
        self._provider = EnvProvider(
            capability=capability_getter,
            kernel_config=kernel_config,
            cfg=ctx.config,
        )
        ctx.capabilities.provide("tool_provider", self._provider, priority=55)
        # 后台预构建（api.v1 attach 之后）复用同一个执行器，避免两套沙箱口径。
        ctx.capabilities.provide("env_runner", self._provider, priority=10)

    async def teardown(self) -> None:
        self._provider = None


__all__ = ["Config", "EnvProvider", "Plugin", "SandboxRunner"]

"""tools.jobs：受控后台命令 + job 查询/输出/终止。

启动路径复用 tools.code 的 Linux bwrap 约束（只读根、工作区可写、网络由
`sandbox_network` 控制，默认对齐 DSH 放开），
输出落 data_dir；job 元数据落 SQLite。进程不跨网关重启存活。
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from portico.kernel.access import ACCESS_CONTROL_CAPABILITY
from portico.kernel.sandbox import secret_mask_paths
from portico.kernel.sandbox_policy import path_policy
from portico.kernel.storage import migrate
from portico.kernel.tooling import ToolResult, ToolSpec
from portico.sdk import PluginBase

try:
    from .tools_code_linux import build_bwrap_argv, find_bwrap, in_container
except ImportError:  # pragma: no cover - flat plugin import
    try:
        from tools_code_linux import build_bwrap_argv, find_bwrap, in_container
    except ImportError:
        # macOS/测试环境不需要 bwrap；Linux 启动时会 fail-closed。
        build_bwrap_argv = None  # type: ignore[assignment]
        find_bwrap = None  # type: ignore[assignment]

        def in_container() -> bool:  # type: ignore[misc]
            return False

PLUGIN_ID = "tools.jobs"
MAX_OUTPUT = 32768


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    db_name: str = "jobs.db"
    bash_sandbox: str = "auto"
    #: 后台命令是否允许出网；与 tools.code 的 agent.sandbox_network 语义一致。
    sandbox_network: bool = True
    bwrap_bin: str = ""
    #: 仅在部署方明确接受风险时允许无 bwrap 的后台命令；默认 fail-closed。
    allow_unsandboxed: bool = False
    max_runtime_s: float = 3600.0
    max_jobs_per_session: int = 20


def _build_env(workspace: Path) -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(workspace)}
    for key, value in os.environ.items():
        if key.startswith("LC_") or key in ("LANG", "TERM"):
            env[key] = value
    tmp = workspace / ".tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(tmp)
    return env


class JobStore:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def create(self, *, job_id: str, session_id: str, command: str, stdout: str, stderr: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO jobs (id, session_id, command, status, stdout_path, stderr_path, started_at)"
                " VALUES (?, ?, ?, 'running', ?, ?, datetime('now'))",
                (job_id, session_id, command, stdout, stderr),
            )

    def finish(self, job_id: str, *, status: str, exit_code: int | None) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE jobs SET status = ?, exit_code = ?, ended_at = datetime('now') WHERE id = ?",
                (status, exit_code, job_id),
            )

    def get(self, job_id: str, session_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM jobs WHERE id = ? AND session_id = ?", (job_id, session_id)
        ).fetchone()
        return dict(row) if row else None

    def list(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM jobs WHERE session_id = ? ORDER BY started_at DESC", (session_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    def running_count(self, session_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE session_id = ? AND status = 'running'",
            (session_id,),
        ).fetchone()
        return int(row["n"])

    def mark_interrupted(self) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE jobs SET status = 'interrupted', ended_at = datetime('now') WHERE status = 'running'"
            )


class JobProvider:
    plugin_id = PLUGIN_ID

    def __init__(
        self,
        config: Config,
        store: JobStore,
        data_dir: Path,
        *,
        mask_paths: Sequence[str] = (),
        optional_mask_paths: Sequence[str] = (),
        project_policy: Any = None,
        access: Any = None,
        project_env: Any = None,
    ) -> None:
        self._cfg = config
        self._store = store
        self._data_dir = data_dir
        #: 取项目级沙箱覆盖的解析服务（能力 `project_policy`）；拿不到 = 全继承全局。
        self._project_policy = project_policy
        self._access = access
        #: 取项目共享环境（能力 `project_env`）；拿不到 = 不注入环境变量。
        self._project_env = project_env
        # 与 tools.code 同一套遮蔽清单：后台命令同样不能读到宿主密钥目录。
        self._mask_paths = list(mask_paths)
        self._optional_mask_paths = list(optional_mask_paths)
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    def _project_executor_policy(self, session_id: str) -> dict[str, Any]:
        """会话所属项目对沙箱的收紧项；拿不到能力 / 出错都当作「没有覆盖」。"""
        getter = self._project_policy
        if getter is None or not session_id:
            return {}
        try:
            service = getter()
            if service is None:
                return {}
            return dict(service.session_executor_policy(session_id) or {})
        except Exception:  # noqa: BLE001 - 覆盖解析失败就退回全局
            return {}

    def _project_extra_write_roots(self, session_id: str) -> list[str]:
        """会话所属项目额外授权可写的目录；后台命令也要看得见同样的写入点。

        拿不到就当没有——宁可少授权，不能多授权。
        """
        getter = self._project_policy
        if getter is None or not session_id:
            return []
        try:
            service = getter()
            if service is None:
                return []
            policy = service.session_policy(session_id) or {}
            return [str(item) for item in path_policy(policy).get("extra_write_roots") or []]
        except Exception:  # noqa: BLE001 - 解析失败就退回「只有工作区」
            return []

    def _session_env(self, session_id: str) -> dict[str, Any] | None:
        getter = self._project_env
        if getter is None or not session_id:
            return None
        try:
            service = getter()
            if service is None:
                return None
            data = service.session_env(session_id)
        except Exception:  # noqa: BLE001 - 环境接不上不能拖垮后台任务
            return None
        return data if isinstance(data, dict) and data.get("enabled") else None

    def _env_write_roots(self, session_id: str) -> list[str]:
        data = self._session_env(session_id)
        if not data or not data.get("root"):
            return []
        return [] if str(data.get("mode") or "shared") == "read-only" else [str(data["root"])]

    def _env_overrides(self, session_id: str) -> dict[str, str]:
        data = self._session_env(session_id)
        if not data:
            return {}
        out = {str(k): str(v) for k, v in (data.get("env") or {}).items() if str(k) != "PATH"}
        prepend = [str(item) for item in (data.get("path_prepend") or []) if str(item).strip()]
        if prepend:
            base = os.environ.get("PATH", "/usr/bin:/bin")
            out["PATH"] = ":".join([*prepend, base])
        return out

    def _authz_network_off(self, session_id: str) -> bool:
        getter = self._access
        if getter is None or not session_id:
            return False
        try:
            service = getter()
            if service is None:
                return False
            effective = service.effective(session_id)
            if getattr(effective, "mode", "legacy") == "legacy":
                return False
            modes = [grants.network.mode for grants in getattr(effective, "grants", ())]
            return not any(mode == "any" for mode in modes)
        except Exception:  # noqa: BLE001 - 解析失败按最严
            return True

    def _authz_extra_write_roots(self, session_id: str, root: Path) -> list[str]:
        getter = self._access
        if getter is None or not session_id:
            return []
        try:
            service = getter()
            if service is None:
                return []
            _, writes = service.fs_roots(session_id, workspace=str(root))
            return [str(item) for item in writes]
        except Exception:  # noqa: BLE001
            return []

    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="job_start",
                description="Start a background command in the session workspace sandbox. Returns a job id; use job_output to inspect it.",
                parameters={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "timeout_s": {"type": "number", "minimum": 1},
                    },
                    "required": ["command"],
                    "additionalProperties": False,
                },
                requires_approval=True,
                timeout_s=15.0,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="job_list",
                description="List background jobs for this session.",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                requires_approval=False,
                timeout_s=10.0,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="job_output",
                description="Read bounded stdout/stderr for a background job.",
                parameters={
                    "type": "object",
                    "properties": {"job_id": {"type": "string"}},
                    "required": ["job_id"],
                    "additionalProperties": False,
                },
                requires_approval=False,
                timeout_s=10.0,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="job_kill",
                description="Terminate a background job and its process group.",
                parameters={
                    "type": "object",
                    "properties": {"job_id": {"type": "string"}},
                    "required": ["job_id"],
                    "additionalProperties": False,
                },
                requires_approval=False,
                timeout_s=10.0,
                provider=PLUGIN_ID,
            ),
        ]

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        ctx = context or {}
        session_id = str(ctx.get("session_id") or "")
        workspace = str(ctx.get("workspace") or "")
        if not session_id or not workspace:
            raise ValueError("jobs 需要 session_id 和 workspace")
        root = Path(workspace).resolve()
        if name == "job_start":
            return await self._start(session_id, root, arguments)
        if name == "job_list":
            return ToolResult(
                value=self._render_list(self._store.list(session_id)),
                meta={"jobs": self._store.list(session_id)},
            )
        job_id = str(arguments.get("job_id") or "")
        job = self._store.get(job_id, session_id)
        if job is None:
            raise ValueError(f"未知 job：{job_id}")
        if name == "job_output":
            return ToolResult(value=self._read_output(job), meta={"job": job})
        if name == "job_kill":
            proc = self._procs.get(job_id)
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGTERM)
                self._store.finish(job_id, status="killed", exit_code=None)
            return ToolResult(value=f"job {job_id} 已终止", meta={"job_id": job_id, "status": "killed"})
        raise KeyError(f"未知 jobs 工具：{name}")

    def _effective_sandbox(self, session_id: str) -> tuple[Config, list[str]]:
        """全局沙箱 + 项目收紧项 → 本次 job 用的配置与遮蔽清单。"""
        policy = self._project_executor_policy(session_id)
        if not policy:
            return self._cfg, self._mask_paths
        updates: dict[str, Any] = {}
        mode = policy.get("bash_sandbox")
        # 只认 Literal 里的三个值：`model_copy(update=...)` 不重新校验，
        # 放进来一个非法字符串就会一路传到 build_bwrap_argv。
        if mode in ("auto", "bwrap", "none"):
            updates["bash_sandbox"] = mode
        network = policy.get("sandbox_network")
        if isinstance(network, bool):
            updates["sandbox_network"] = network
        cfg = self._cfg.model_copy(update=updates) if updates else self._cfg
        masks = list(self._mask_paths)
        for raw in policy.get("secret_masks") or []:
            text = str(raw)
            if text not in masks:
                masks.append(text)
        return cfg, masks

    async def _start(self, session_id: str, root: Path, arguments: dict[str, Any]) -> ToolResult:
        cfg, mask_paths = self._effective_sandbox(session_id)
        if self._authz_network_off(session_id):
            cfg = cfg.model_copy(update={"sandbox_network": False})
        getter = self._access
        if getter is not None:
            try:
                service = getter()
                if service is not None:
                    decision = service.check_path(
                        session_id, root, "write", workspace=str(root)
                    )
                    if not decision.allowed:
                        with contextlib.suppress(Exception):
                            service.audit_decision(
                                session_id,
                                resource_type="path",
                                resource=str(root),
                                action="job_start",
                                decision=decision,
                            )
                        raise ValueError(f"[permission_denied] {decision.reason}")
            except ValueError:
                raise
            except Exception as exc:  # noqa: BLE001 - 授权失败 fail-closed
                raise ValueError(f"[permission_denied] 授权服务不可用：{exc}") from exc
        command = str(arguments.get("command") or "")
        if not command.strip():
            raise ValueError("command 不能为空")
        if self._store.running_count(session_id) >= self._cfg.max_jobs_per_session:
            raise ValueError("该会话后台 job 数量已达上限")
        timeout_s = min(
            max(1.0, float(arguments.get("timeout_s") or self._cfg.max_runtime_s)),
            self._cfg.max_runtime_s,
        )
        job_id = f"job_{uuid4().hex[:12]}"
        job_dir = self._data_dir / "jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = job_dir / "stdout.log"
        stderr_path = job_dir / "stderr.log"
        env = _build_env(root)
        env.update(self._env_overrides(session_id))
        bash_bin = shutil.which("bash") or "/bin/bash"
        argv = [bash_bin, "--noprofile", "--norc", "-c", command]
        sandbox = "none"
        if cfg.bash_sandbox != "none" and sys.platform.startswith("linux"):
            if find_bwrap is None or build_bwrap_argv is None:
                bwrap = None
            else:
                bwrap = find_bwrap(cfg.bwrap_bin)
            if bwrap is not None:
                argv = build_bwrap_argv(
                    bwrap=bwrap,
                    workspace=root,
                    command=command,
                    env=env,
                    mask_paths=mask_paths,
                    optional_mask_paths=self._optional_mask_paths,
                    # 与前台 bash 一致：项目额外授权可写的目录也要挂进沙箱，
                    # 否则同一个项目里前台能写、后台任务写不了。
                    extra_write_roots=[
                        *self._project_extra_write_roots(session_id),
                        *self._authz_extra_write_roots(session_id, root),
                        *self._env_write_roots(session_id),
                    ],
                    bash=bash_bin,
                    mount_proc=not in_container(),
                    allow_network=cfg.sandbox_network,
                )
                sandbox = "bwrap"
            elif not cfg.allow_unsandboxed:
                raise ValueError(
                    "jobs 沙箱不可用（找不到 bwrap）；默认拒绝无沙箱后台命令。"
                    "如部署方明确接受风险，设置 tools.jobs.allow_unsandboxed=true。"
                )
            else:
                sandbox = "none-explicit"
        elif cfg.bash_sandbox == "none":
            if not cfg.allow_unsandboxed:
                raise ValueError(
                    "jobs bash_sandbox=none 是显式无沙箱模式；还需 allow_unsandboxed=true。"
                )
            sandbox = "none-explicit"
        out = stdout_path.open("wb")
        err = stderr_path.open("wb")
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(root),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
        except OSError as exc:
            out.close()
            err.close()
            raise ValueError(f"无法启动 job：{exc}") from exc
        finally:
            with contextlib.suppress(Exception):
                out.close()
                err.close()
        self._store.create(
            job_id=job_id,
            session_id=session_id,
            command=command,
            stdout=str(stdout_path),
            stderr=str(stderr_path),
        )
        self._procs[job_id] = proc

        async def wait() -> None:
            try:
                code = await asyncio.wait_for(proc.wait(), timeout=timeout_s)
                status = "exited" if code == 0 else "failed"
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
                status = "timeout"
                code = None
            except asyncio.CancelledError:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
            finally:
                self._procs.pop(job_id, None)
            self._store.finish(job_id, status=status, exit_code=code)

        task = asyncio.create_task(wait())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        warning = "\n[警告] 本次 job 在无沙箱模式运行。" if sandbox == "none-explicit" else ""
        return ToolResult(
            value=f"started {job_id} ({sandbox}){warning}",
            meta={"job_id": job_id, "status": "running", "sandbox": sandbox},
        )

    def _read_output(self, job: dict[str, Any]) -> str:
        chunks = []
        for label, key in (("[stdout]", "stdout_path"), ("[stderr]", "stderr_path")):
            path = Path(job[key])
            try:
                data = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                data = ""
            if len(data) > MAX_OUTPUT:
                data = data[: MAX_OUTPUT // 2] + "\n…[truncated]…\n" + data[-MAX_OUTPUT // 2 :]
            chunks.append(f"{label}\n{data or '（无输出）'}")
        chunks.append(f"[status: {job['status']}]")
        return "\n".join(chunks)

    @staticmethod
    def _render_list(jobs: list[dict[str, Any]]) -> str:
        if not jobs:
            return "没有后台 job。"
        return "\n".join(
            f"- {job['id']} [{job['status']}] {job['command'][:80]}" for job in jobs
        )

    async def teardown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        for proc in list(self._procs.values()):
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        self._procs.clear()
        self._store.mark_interrupted()


class Plugin(PluginBase):
    config_model = Config

    def __init__(self) -> None:
        self._conn: Any = None
        self._provider: JobProvider | None = None

    async def setup(self, ctx: Any) -> None:
        conn = ctx.storage.sqlite(name=ctx.config.db_name)
        try:
            migrate(conn, ctx.plugin_id, Path(__file__).parent / "migrations")
        except Exception:
            conn.close()
            raise
        self._conn = conn
        store = JobStore(conn)
        store.mark_interrupted()
        # 沙箱网络跟随内核 agent.sandbox_network，避免后台 job 绕过部署方的选择。
        agent = getattr(getattr(ctx.runtime, "config", None), "agent", None)
        cfg = ctx.config
        if agent is not None:
            cfg = cfg.model_copy(
                update={
                    "sandbox_network": bool(
                        getattr(agent, "sandbox_network", cfg.sandbox_network)
                    )
                }
            )
        # 后台命令与 tools.code 用同一套遮蔽清单（数据目录 / 配置目录 / ~/.ssh）。
        kernel_config = getattr(ctx.runtime, "config", None)
        if kernel_config is None:
            required_masks: list[str] = []
            optional_masks: list[str] = []
        else:
            required_paths, optional_paths = secret_mask_paths(kernel_config)
            required_masks = [str(path) for path in required_paths]
            optional_masks = [str(path) for path in optional_paths]
        self._provider = JobProvider(
            cfg,
            store,
            Path(ctx.data_dir),
            mask_paths=required_masks,
            optional_mask_paths=optional_masks,
            # 项目级沙箱覆盖：现取能力（api.v1 提供），拿不到就全继承全局。
            project_policy=lambda: ctx.capabilities.get("project_policy"),
            access=lambda: ctx.capabilities.get(ACCESS_CONTROL_CAPABILITY),
            project_env=lambda: ctx.capabilities.get("project_env"),
        )
        ctx.capabilities.provide("tool_provider", self._provider, priority=50)

    async def teardown(self) -> None:
        if self._provider is not None:
            await self._provider.teardown()
        self._provider = None
        if self._conn is not None:
            self._conn.close()
            self._conn = None


__all__ = ["Config", "JobProvider", "JobStore", "Plugin"]

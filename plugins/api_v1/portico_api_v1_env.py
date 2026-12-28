"""`project_env` 能力：把会话映射到项目的共享环境区。

为什么在 api.v1：只有这里有 `sessions` 表（会话 → 项目 → 仓库 → worktree）与
事件落库；内核 `portico.kernel.envs` 是纯逻辑，不碰 DB。

使用方：tools.code / tools.jobs（取可写根与环境变量）、plugins.env（env_step）、
kernel.prompt（环境卡片）。没有 api.v1 时这些插件拿不到能力，行为退回现状。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from portico.kernel.envs import ProjectEnvService

PROJECT_ENV_CAPABILITY = "project_env"

LOGGER = logging.getLogger("portico.api.v1")


class ProjectEnvCapability:
    """按会话提供共享环境：attach、查询、构建、审计。"""

    def __init__(
        self,
        store: Any,
        *,
        agent_config: Callable[[], Any],
        logger: logging.Logger | None = None,
    ) -> None:
        self._store = store
        self._agent_config = agent_config
        self._logger = logger or LOGGER
        self._cache: dict[str, dict[str, Any]] = {}
        #: 同一项目同一步骤只允许一个构建（后台预构建与手动 env_step 可能撞车）。
        self._building: set[tuple[str, str]] = set()

    # ---------- 构造 ----------

    def _service(self) -> ProjectEnvService:
        return ProjectEnvService(self._agent_config(), logger=self._logger)

    def _session(self, session_id: str) -> dict[str, Any] | None:
        try:
            return self._store.get_session(session_id)
        except Exception as exc:  # noqa: BLE001 - 库坏了不能把工具一起弄死
            self._logger.warning("读会话失败（%s）：%s", session_id, exc)
            return None

    # ---------- 查询 / attach ----------

    def session_env(self, session_id: str, *, refresh: bool = False) -> dict[str, Any] | None:
        """返回会话的环境快照；没 attach 过就现场算一份并落库。关闭时返回 None。"""
        if not session_id:
            return None
        if not refresh and session_id in self._cache:
            data = self._cache[session_id]
            return data if data.get("enabled") else None
        data = None if refresh else self._store.session_env(session_id)
        if data and data.get("enabled") and data.get("root") and not Path(str(data["root"])).is_dir():
            data = None  # 环境区被删/迁移：重新 attach，别把死路径塞给工具
        if not data or not data.get("enabled"):
            data = self.attach_session(session_id)
        if not data or not data.get("enabled"):
            return None
        self._cache[session_id] = data
        return data

    def attach_session(self, session_id: str) -> dict[str, Any] | None:
        """给会话接上共享环境；失败只记事件，不阻断这一轮。"""
        session = self._session(session_id)
        if session is None:
            return None
        project_id = str(session.get("project_id") or "")
        repo = str(session.get("repo") or "")
        worktree = str(session.get("workspace") or "")
        status = str(session.get("worktree_status") or "none")
        if not project_id or not repo or not worktree:
            return {"enabled": False, "reason": "not-project"}
        if status != "active":
            return {"enabled": False, "reason": f"worktree {status}"}
        if not Path(repo).is_dir() or not Path(worktree).is_dir():
            return {"enabled": False, "reason": "workspace-missing"}
        service = self._service()
        if not service.enabled:
            return {"enabled": False, "mode": service.mode}
        try:
            data = service.attach(
                session_id=session_id,
                project_id=project_id,
                repo=Path(repo),
                worktree=Path(worktree),
            )
        except Exception as exc:  # noqa: BLE001 - 环境坏了不能阻断会话
            self._logger.warning("attach 共享环境失败（%s）：%s", session_id, exc)
            data = {"enabled": False, "error": str(exc)}
        if data.get("enabled"):
            self._store.set_session_env(session_id, data)
            self._cache[session_id] = data
            self.record(session_id, "env.attach", {
                "root": data.get("root"),
                "pending": data.get("pending"),
                "warnings": data.get("warnings"),
            })
        return data

    def update_session_env(self, session_id: str, data: dict[str, Any]) -> None:
        self._store.set_session_env(session_id, data)
        self._cache[session_id] = data

    def status(self, session_id: str) -> dict[str, Any] | None:
        session = self._session(session_id)
        if session is None:
            return None
        project_id = str(session.get("project_id") or "")
        repo = str(session.get("repo") or "")
        if not project_id or not repo:
            return {"enabled": False, "reason": "not-project"}
        worktree = session.get("workspace")
        try:
            return self._service().doctor(
                project_id=project_id, repo=Path(repo), worktree=Path(worktree) if worktree else None
            )
        except Exception as exc:  # noqa: BLE001
            return {"enabled": False, "error": str(exc)}

    # ---------- 构建 ----------

    async def build_step(
        self,
        session_id: str,
        step_name: str,
        runner: Callable[..., tuple[int, str]],
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """在锁内构建一个 step；成功后重新 attach，把调用方指到新代际。

        构建本身（可能几分钟）丢线程池；DB 读写留在事件循环线程——api.v1 的
        SQLite 连接是线程绑定的（`check_same_thread`），跨线程用会直接抛错。
        """
        session = self._session(session_id)
        if session is None:
            return {"ok": False, "error": "会话不存在"}
        project_id = str(session.get("project_id") or "")
        repo = str(session.get("repo") or "")
        worktree = str(session.get("workspace") or "")
        if not project_id or not repo or not worktree:
            return {"ok": False, "error": "这个会话没有绑定项目/仓库，不能使用共享环境"}
        service = self._service()
        if not service.enabled:
            return {"ok": False, "error": f"共享环境未开启（env_mode={service.mode}）"}
        key = (project_id, step_name)
        if key in self._building:
            return {"ok": False, "step": step_name, "error": "该步骤正在构建，稍后用 env_status 查看"}
        self._building.add(key)
        try:
            return await self._build_locked(
                service, session_id, project_id, repo, worktree, step_name, runner, force
            )
        finally:
            self._building.discard(key)

    async def _build_locked(
        self,
        service: Any,
        session_id: str,
        project_id: str,
        repo: str,
        worktree: str,
        step_name: str,
        runner: Callable[..., tuple[int, str]],
        force: bool,
    ) -> dict[str, Any]:
        if not force:
            status = service.status(project_id=project_id, repo=Path(repo))
            for item in status.get("steps") or []:
                if item.get("name") == step_name and item.get("ready"):
                    return {"ok": True, "step": step_name, "generation": item.get("generation"), "skipped": True}
        result = await asyncio.to_thread(
            service.build,
            project_id=project_id,
            repo=Path(repo),
            worktree=Path(worktree),
            step_name=step_name,
            runner=runner,
            force=force,
        )
        payload = result.as_dict()
        if result.ok:
            # 重新 attach：链接指到新代际，pending 里去掉刚建好的（只碰文件系统）。
            data = await asyncio.to_thread(
                service.attach,
                session_id=session_id,
                project_id=project_id,
                repo=Path(repo),
                worktree=Path(worktree),
            )
            self.update_session_env(session_id, data)
            payload["env"] = data
        self.record(session_id, "env.step", {
            "step": payload.get("step"),
            "ok": payload.get("ok"),
            "generation": payload.get("generation"),
            "duration_ms": payload.get("duration_ms"),
            "error": payload.get("error"),
        })
        return payload

    # ---------- 审计 ----------

    def record(self, session_id: str, type: str, payload: dict[str, Any]) -> None:
        try:
            self._store.append_state_event(session_id=session_id, type=type, payload=payload)
        except Exception as exc:  # noqa: BLE001 - 审计失败不能影响工具
            self._logger.warning("环境事件落库失败（%s/%s）：%s", session_id, type, exc)


__all__ = ["PROJECT_ENV_CAPABILITY", "ProjectEnvCapability"]

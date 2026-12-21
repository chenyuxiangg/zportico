"""项目级沙箱覆盖的解析服务：把「库里的覆盖 + 当前全局 agent 段」算成生效值。

tool.runtime / tools.code / tools.jobs 都需要「这个会话所属项目把沙箱改成了什么」，
但它们都不该直接读 api.v1 的 SQLite。这里把它包成一个**能力**（`project_policy`）：

- 提供方：api.v1（唯一有 projects 表的地方）；
- 使用方：按住话调用，拿不到能力就当作「没有覆盖」——插件可以单独启用，
  没有 api.v1 时行为与加这个功能之前完全一致（全继承全局）。

覆盖值的合法性在这里再校验一次，而不是只信写入口：全局边界可能在写入**之后**
收紧（部署方把 `bash_sandbox` 从 `none` 改成 `bwrap`，或关掉
`allow_project_relax`），旧的项目配置必须当场退化成继承全局，而不是继续放宽。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from portico.kernel.sandbox_policy import (
    EXTRA_ROOT_FIELDS,
    approval_policy,
    effective_policy,
    executor_policy,
    resolved_values,
)

LOGGER = logging.getLogger("portico.api.v1")

#: 能力名：项目级沙箱覆盖的解析服务。
PROJECT_POLICY_CAPABILITY = "project_policy"


class ProjectPolicyService:
    """按会话解析项目覆盖；结果已按当前全局配置过滤。"""

    def __init__(
        self,
        store: Any,
        *,
        agent_config: Callable[[], Any],
    ) -> None:
        self._store = store
        self._agent_config = agent_config

    def _global_agent(self) -> Any:
        try:
            return self._agent_config()
        except Exception:  # noqa: BLE001 - 读配置失败就当作没配，不阻断工具
            return None

    # ----- 解析 -----

    def session_policy(self, session_id: str) -> dict[str, Any]:
        """会话所属项目的**生效**覆盖（未设 / 已失效的字段不出现）。"""
        if not session_id:
            return {}
        try:
            raw = self._store.session_project_agent(session_id)
        except Exception as exc:  # noqa: BLE001 - 库坏了不能把工具一起弄死
            LOGGER.warning("读项目沙箱覆盖失败（%s）：%s", session_id, exc)
            return {}
        if not raw:
            return {}
        agent = self._global_agent()
        cleaned = effective_policy(agent, raw)
        dropped = sorted(set(raw) - set(cleaned))
        if dropped:
            LOGGER.info(
                "项目沙箱覆盖里这些字段已失效（比当前全局更宽松），按继承处理：%s",
                "、".join(dropped),
            )
        return cleaned

    def session_executor_policy(self, session_id: str) -> dict[str, Any]:
        """执行器关心的那几项（沙箱模式 / 网络 / 额外遮蔽）。"""
        return executor_policy(self.session_policy(session_id))

    def session_approval_policy(self, session_id: str) -> dict[str, Any]:
        """审批关心的那两项（模式 / 放行白名单）。"""
        return approval_policy(self.session_policy(session_id))

    # ----- 给界面 -----

    def project_view(self, project_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """`(项目覆盖, 最终生效值)`；未知项目返回两个空字典（调用方先查存在性）。"""
        project = self._store.get_project(project_id)
        if project is None:
            return {}, {}
        agent = self._global_agent()
        overrides = effective_policy(agent, project.get("agent"))
        return overrides, resolved_values(agent, project.get("agent"))

    # ----- 写入前的路径检查 -----

    @staticmethod
    def check_mask_paths(paths: list[str] | None) -> None:
        """项目点名的遮蔽路径必须真实存在：写错路径要当场报错。

        与全局 `agent.secret_masks` 语义一致（点名 = 必须遮蔽）——不存在就退回
        全局列表，等于悄悄少遮一层，这是最不该静默失败的地方。
        """
        for raw in paths or []:
            path = Path(str(raw)).expanduser()
            if not path.exists():
                raise ValueError(f"要遮蔽的路径不存在：{path}")

    @staticmethod
    def check_extra_roots(overrides: dict[str, Any]) -> None:
        """额外授权目录必须真实存在且是目录。

        与遮蔽路径同理：写错的路径会让工具侧静默退回「只有工作区」，
        用户在界面上看到「已授权」但实际读不到，是最难查的一类问题。
        目录归属（必须在 `allowed_roots` 内）由 `sandbox_policy` 校验，
        这里只管「这个路径现在确实是能用的目录」。
        """
        for field in EXTRA_ROOT_FIELDS:
            for raw in overrides.get(field) or []:
                path = Path(str(raw)).expanduser()
                if not path.exists():
                    raise ValueError(f"{field} 里的路径不存在：{path}")
                if not path.is_dir():
                    raise ValueError(f"{field} 里的路径不是目录：{path}")


__all__ = ["PROJECT_POLICY_CAPABILITY", "ProjectPolicyService"]

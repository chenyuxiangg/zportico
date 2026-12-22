"""统一授权契约：工具、会话与资源插件之间的最小接口。

这一层只定义数据类型与 Protocol，不依赖任何插件。`auth.worktoken` 提供
`access_control` 能力，`tool.runtime` / `tools.code` / `tools.jobs` /
`tools.web` 通过能力名消费它；没有该能力时，所有消费方保持旧行为。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .tooling import ToolSpec

#: 工作令牌鉴权服务的能力名。
ACCESS_CONTROL_CAPABILITY = "access_control"


@dataclass(frozen=True)
class AccessDecision:
    """一次授权判定的结果。

    `reason` 是给人/模型看的一句话；`rule` 是命中的规则（便于审计）；
    `token_ids` / `token_names` 说明是谁给的权限。拒绝时也要尽量填全，
    否则界面只能显示「未授权」而说不清缺什么。
    """

    allowed: bool
    reason: str = ""
    rule: str = ""
    token_ids: tuple[str, ...] = ()
    token_names: tuple[str, ...] = ()

    @classmethod
    def allow(cls, *, rule: str = "", token_ids: Sequence[str] = (), token_names: Sequence[str] = ()) -> AccessDecision:
        return cls(True, rule=rule, token_ids=tuple(token_ids), token_names=tuple(token_names))

    @classmethod
    def deny(
        cls,
        reason: str,
        *,
        rule: str = "",
        token_ids: Sequence[str] = (),
        token_names: Sequence[str] = (),
    ) -> AccessDecision:
        return cls(
            False,
            reason=reason,
            rule=rule,
            token_ids=tuple(token_ids),
            token_names=tuple(token_names),
        )

    def as_meta(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "rule": self.rule,
            "token_ids": list(self.token_ids),
            "token_names": list(self.token_names),
        }


@dataclass(frozen=True)
class RepoCredential:
    """一次 git 操作解析出的凭证。

    `value` 只交给本次 git 子进程；调用方不得把它写进日志、meta 或模型结果。
    """

    name: str
    value: str


class PathGuard(Protocol):
    """`WorkspaceFS` 解析出绝对路径后的最后一道授权检查。"""

    def __call__(self, path: Path, write: bool) -> None: ...


class AccessController(Protocol):
    """工作令牌鉴权服务对其它插件暴露的接口。"""

    def effective(self, session_id: str) -> Any:
        """返回会话的生效授权快照（实现方决定具体类型）。"""

    def filter_tools(self, session_id: str, specs: Sequence[ToolSpec]) -> list[ToolSpec]: ...

    def check_tool(self, session_id: str, tool: str) -> AccessDecision: ...

    def check_path(
        self,
        session_id: str,
        path: str | Path,
        mode: str,
        *,
        workspace: str | Path | None = None,
        project: str | Path | None = None,
    ) -> AccessDecision: ...

    def path_guard(
        self,
        session_id: str,
        *,
        workspace: str | Path,
        project: str | Path | None = None,
    ) -> PathGuard: ...

    def fs_roots(
        self,
        session_id: str,
        *,
        workspace: str | Path,
        project: str | Path | None = None,
    ) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
        """返回 `(额外只读根, 额外可写根)`；没有令牌时为空。"""

    def check_repo(
        self,
        session_id: str,
        remote: str,
        action: str,
        branch: str = "",
    ) -> AccessDecision: ...

    def repo_credential(
        self,
        session_id: str,
        remote: str,
        action: str,
        branch: str = "",
    ) -> RepoCredential | None: ...

    def check_host(self, session_id: str, host: str) -> AccessDecision: ...

    def check_secret(self, session_id: str, name: str) -> AccessDecision: ...

    def check_skill(self, session_id: str, name: str) -> AccessDecision: ...

    def resolve_secret(self, session_id: str, name: str) -> str | None: ...

    def requires_approval(self, session_id: str, tool: str) -> bool: ...


__all__ = [
    "ACCESS_CONTROL_CAPABILITY",
    "AccessController",
    "AccessDecision",
    "PathGuard",
    "RepoCredential",
]

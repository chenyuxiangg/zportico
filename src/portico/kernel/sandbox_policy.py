"""项目级沙箱权限覆盖：`agent` 段的一个受控子集，按项目各存一份。

**为什么需要这一层**：`agent` 段（沙箱模式、沙箱网络、审批模式）原本是进程级单例，
一个网关只能有一套边界。项目之间差别很大（有的仓库可以出网装依赖，有的必须只读
加离线），部署方于是要么全局放开、要么全局收紧，两头都不对。

**三个取舍**：

1. **只认白名单字段**。`bash_sandbox` / `sandbox_network` / `approval_mode` /
   `auto_approve` / `secret_masks` 可以按项目覆盖；`allowed_roots`、
   `default_workspace`、预算、worktree 根这些是**部署级边界**，项目不能改——
   否则项目一建就能把工作区指到 `/`。
2. **默认只能更严**。项目可以把沙箱收紧（bwrap、断网、审批改成 always），
   但不能放宽。放宽要部署方在 `agent.allow_project_relax: true` 里显式开门：
   被管对象（仓库里的代码、模型写出来的配置）不该能改自己头顶的墙。
3. **没设的字段继承全局**。`None` / 缺键 = 跟随 `agent` 段，读的时候现算，
   所以部署方改全局立刻对所有项目生效。

这一层只做「这份覆盖合不合法」和「最终生效值是什么」，不碰数据库、不碰工具：
存储归 api.v1，执行归 tools.code / tools.jobs / tool.runtime。
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

#: 项目可以覆盖的字段（顺序即界面上的顺序）。
PROJECT_POLICY_FIELDS: tuple[str, ...] = (
    "bash_sandbox",
    "sandbox_network",
    "approval_mode",
    "auto_approve",
    "secret_masks",
    "extra_read_roots",
    "extra_write_roots",
)

#: 列表型字段：继承/生效值缺失时按空列表处理（其余字段缺失即「继承全局」）。
_LIST_POLICY_FIELDS: tuple[str, ...] = (
    "auto_approve",
    "secret_masks",
    "extra_read_roots",
    "extra_write_roots",
)

#: 这些字段只能通过「额外授权路径」放宽，且路径必须落在全局 allowed_roots 之内。
#: 它们属于**放宽**方向：加一个目录 = 让这个项目能碰工作区之外的东西。
EXTRA_ROOT_FIELDS: tuple[str, ...] = ("extra_read_roots", "extra_write_roots")

#: 沙箱模式收紧方向：none < auto < bwrap（rank 越大越严）。
_SANDBOX_RANK = {"none": 0, "auto": 1, "bwrap": 2}
#: 审批模式收紧方向：auto < partition < manual < always（rank 越大越严）。
_APPROVAL_RANK = {"auto": 0, "partition": 1, "manual": 2, "always": 3}


class ProjectPolicyError(ValueError):
    """项目覆盖不合法：类型不对，或者试图放宽全局边界。"""


class ProjectPolicy(BaseModel):
    """一个项目的沙箱权限覆盖；缺省字段 = 继承全局。"""

    model_config = ConfigDict(extra="forbid")

    #: Linux bash 沙箱模式：auto / bwrap / none。
    bash_sandbox: Literal["auto", "bwrap", "none"] | None = None
    #: 沙箱内 bash 是否允许出网。
    sandbox_network: bool | None = None
    #: 工具审批模式：manual / auto / partition / always。
    approval_mode: Literal["manual", "auto", "partition", "always"] | None = None
    #: partition 模式的放行白名单（支持 `mcp__*` 通配）。
    auto_approve: list[str] | None = None
    #: 额外遮蔽的宿主敏感路径；只能是全局列表的超集（加遮蔽 = 收紧）。
    secret_masks: list[str] | None = None
    #: 工作区之外**额外授权只读**的路径；必须落在全局 allowed_roots 内（放宽）。
    extra_read_roots: list[str] | None = None
    #: 工作区之外**额外授权可写**的路径（隐含可读）；同样受 allowed_roots 约束。
    extra_write_roots: list[str] | None = None


def _global_value(global_agent: Any, field: str) -> Any:
    """读全局 agent 段的字段；拿不到就当作没配（不阻断校验）。"""
    if global_agent is None:
        return None
    if isinstance(global_agent, dict):
        return global_agent.get(field)
    return getattr(global_agent, field, None)


def _clean_list(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    out: list[str] = []
    for item in value:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _outside_allowed_roots(paths: list[str] | None, allowed_roots: Any) -> list[str]:
    """哪些路径不在部署方 `allowed_roots` 之内（返回原样字符串，用于报错）。

    这是**硬上限**：额外授权根本来就是「碰工作区之外」的放宽，若还能越出
    部署方给 agent 划定的范围，项目配置就等于能把围栏开到 `/`。所以这一条
    与 `allow_project_relax` 无关，永远生效。

    比较用 realpath：符号链接指到 allowed_roots 之外要按真实位置判定。
    未配置 `allowed_roots` 时一律拒绝（fail-closed）——没划范围就没法证明
    它在范围内。
    """
    roots: list[Path] = []
    for raw in _clean_list(allowed_roots) or []:
        with contextlib.suppress(OSError, RuntimeError):
            roots.append(Path(str(raw)).expanduser().resolve())
    out: list[str] = []
    for item in _clean_list(paths) or []:
        try:
            target = Path(str(item)).expanduser().resolve()
        except (OSError, RuntimeError):
            out.append(str(item))
            continue
        if not any(target == root or root in target.parents for root in roots):
            out.append(str(item))
    return out


def _relax_reason(field: str, value: Any, global_value: Any) -> str | None:
    """`value` 相对 `global_value` 是否放宽；放宽时返回一句人话，否则 None。"""
    if field == "bash_sandbox":
        if _SANDBOX_RANK.get(str(value), 0) < _SANDBOX_RANK.get(str(global_value), 0):
            return f"沙箱模式 {value} 比全局的 {global_value} 更宽松"
        return None
    if field == "sandbox_network":
        # 全局断网、项目要出网 = 放宽。
        if value is True and global_value is False:
            return "全局已断网，项目不能单独放开网络"
        return None
    if field == "approval_mode":
        if _APPROVAL_RANK.get(str(value), 0) < _APPROVAL_RANK.get(str(global_value), 0):
            return f"审批模式 {value} 比全局的 {global_value} 更宽松"
        return None
    if field == "auto_approve":
        # 多列一个放行项 = 少问一次 = 放宽；只能收窄成全局列表的子集。
        base = set(_clean_list(global_value) or [])
        extra = [item for item in (value or []) if item not in base]
        if extra:
            return f"放行白名单比全局多了 {', '.join(extra)}（多放行 = 放宽）"
        return None
    if field == "secret_masks":
        base = set(_clean_list(global_value) or [])
        missing = sorted(base - set(value or []))
        if missing:
            return f"遮蔽清单少了 {', '.join(missing)}（少遮蔽 = 放宽）"
        return None
    if field in EXTRA_ROOT_FIELDS:
        # 全局没有对应字段可比，放宽方向固定：非空即越出「只碰工作区」。
        added = [item for item in (value or []) if str(item).strip()]
        if added:
            kind = "只读" if field == "extra_read_roots" else "可写"
            return f"额外授权{kind}目录 {', '.join(added)} 超出了会话工作区"
        return None
    return None


def check_project_policy(
    overrides: Any,
    global_agent: Any,
    *,
    allow_relax: bool | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """校验一份项目覆盖，返回 `(可用字段, 被丢掉的原因)`。

    单个字段出错只丢那个字段（其余照用），这样全局边界事后收紧时，
    旧的项目配置会**退化成继承全局**而不是整份失效——方向永远是更严。

    未知字段不算错误（存量的多余键在写入时就该被拒），直接忽略。
    """
    if allow_relax is None:
        allow_relax = bool(_global_value(global_agent, "allow_project_relax"))
    if overrides is None:
        return {}, []
    if not isinstance(overrides, dict):
        return {}, ["项目沙箱覆盖必须是映射"]
    kept: dict[str, Any] = {}
    problems: list[str] = []
    for field in PROJECT_POLICY_FIELDS:
        if field not in overrides or overrides[field] is None:
            continue
        single = {field: overrides[field]}
        try:
            parsed = ProjectPolicy.model_validate(single)
        except ValidationError as exc:
            problems.append(f"{field} 取值非法：{exc.errors()[0].get('msg', '类型不对')}")
            continue
        value = getattr(parsed, field)
        if value is None:
            continue
        if isinstance(value, list):
            value = _clean_list(value)
        if field in EXTRA_ROOT_FIELDS:
            # 额外授权根：先看是否落在部署边界内（与开关无关，硬约束），
            # 再看放宽开关是否打开。顺序不能反——越界的路径即使开了放宽也不许。
            escaped = _outside_allowed_roots(value, _global_value(global_agent, "allowed_roots"))
            if escaped:
                problems.append(
                    f"{field} 里的路径不在部署方允许的目录范围内：{', '.join(escaped)}"
                    f"（agent.allowed_roots 是硬上限）"
                )
                continue
            if not allow_relax:
                reason = _relax_reason(field, value, None)
                if reason is not None:
                    problems.append(reason)
                    continue
            kept[field] = value
            continue
        global_value = _global_value(global_agent, field)
        if not allow_relax and global_value is not None:
            reason = _relax_reason(field, value, global_value)
            if reason is not None:
                problems.append(reason)
                continue
        kept[field] = value
    return kept, problems


def validate_project_policy(
    overrides: Any,
    global_agent: Any,
    *,
    allow_relax: bool | None = None,
) -> dict[str, Any]:
    """严格校验：任何一处放宽或类型错误都抛 `ProjectPolicyError`。

    写入口（`PUT /projects/{id}/agent`）走这条，一次把所有问题讲清楚，
    不做「部分写入」——界面点了保存就该知道自己到底存进去了什么。
    """
    if allow_relax is None:
        allow_relax = bool(_global_value(global_agent, "allow_project_relax"))
    if overrides is not None and not isinstance(overrides, dict):
        raise ProjectPolicyError("项目沙箱覆盖必须是映射")
    unknown = [key for key in (overrides or {}) if key not in PROJECT_POLICY_FIELDS]
    if unknown:
        raise ProjectPolicyError(
            f"项目不能覆盖这些字段：{', '.join(sorted(unknown))}"
            f"（只能配 {'、'.join(PROJECT_POLICY_FIELDS)}）"
        )
    kept, problems = check_project_policy(
        overrides, global_agent, allow_relax=allow_relax
    )
    if problems:
        hint = "" if allow_relax else "；项目只能把沙箱改得更严，放宽需要部署方打开 agent.allow_project_relax"
        raise ProjectPolicyError("；".join(problems) + hint)
    return kept


def effective_policy(
    global_agent: Any,
    overrides: Any,
    *,
    allow_relax: bool | None = None,
) -> dict[str, Any]:
    """项目实际生效的覆盖；过期字段（全局已收紧）会自动退化成继承。"""
    if allow_relax is None:
        allow_relax = bool(_global_value(global_agent, "allow_project_relax"))
    kept, _ = check_project_policy(overrides, global_agent, allow_relax=allow_relax)
    return kept


def resolved_values(
    global_agent: Any,
    overrides: Any,
    *,
    allow_relax: bool | None = None,
) -> dict[str, Any]:
    """把「全局 + 项目覆盖」算成最终值，给界面和日志看。"""
    if allow_relax is None:
        allow_relax = bool(_global_value(global_agent, "allow_project_relax"))
    policy = effective_policy(global_agent, overrides, allow_relax=allow_relax)
    out: dict[str, Any] = {}
    for field in PROJECT_POLICY_FIELDS:
        if field in policy:
            out[field] = policy[field]
            continue
        value = _global_value(global_agent, field)
        if field in _LIST_POLICY_FIELDS:
            value = _clean_list(value) or []
        out[field] = value
    return out


def inherited_values(global_agent: Any) -> dict[str, Any]:
    """全局默认值（界面里「继承」那一栏显示的就是它）。"""
    out: dict[str, Any] = {}
    for field in PROJECT_POLICY_FIELDS:
        value = _global_value(global_agent, field)
        if field in _LIST_POLICY_FIELDS:
            value = _clean_list(value) or []
        out[field] = value
    return out


#: 项目覆盖里会影响沙箱执行的那几个字段（tools.code / tools.jobs 只认这些）。
EXECUTOR_POLICY_FIELDS: tuple[str, ...] = ("bash_sandbox", "sandbox_network", "secret_masks")
#: 项目覆盖里会影响审批判定的字段（tool.runtime 只认这些）。
APPROVAL_POLICY_FIELDS: tuple[str, ...] = ("approval_mode", "auto_approve")
#: 项目覆盖里决定「文件工具能碰哪些路径」的字段（tools.code 的围栏只认这两个）。
PATH_POLICY_FIELDS: tuple[str, ...] = EXTRA_ROOT_FIELDS


def path_policy(policy: Any) -> dict[str, Any]:
    """从上下文里那份策略中挑出围栏关心的字段（额外只读 / 可写根）。

    返回的列表已去重、去空；字段缺省即「没有额外授权」，与改动前一致。
    """
    if not isinstance(policy, dict):
        return {}
    out: dict[str, Any] = {}
    for field in PATH_POLICY_FIELDS:
        value = _clean_list(policy.get(field))
        if value:
            out[field] = value
    return out


def executor_policy(policy: Any) -> dict[str, Any]:
    """从上下文里那份策略中挑出执行器关心的字段；空字典 = 全继承全局。"""
    if not isinstance(policy, dict):
        return {}
    return {
        field: policy[field]
        for field in EXECUTOR_POLICY_FIELDS
        if policy.get(field) is not None
    }


def approval_policy(policy: Any) -> dict[str, Any]:
    """从上下文里那份策略中挑出审批关心的字段；空字典 = 全继承全局。"""
    if not isinstance(policy, dict):
        return {}
    return {
        field: policy[field]
        for field in APPROVAL_POLICY_FIELDS
        if policy.get(field) is not None
    }


def policy_from_payload(payload: Any) -> dict[str, Any]:
    """把库里存的那份 JSON 原样读成字典（坏数据当作没有覆盖）。"""
    if not isinstance(payload, dict):
        return {}
    return {field: payload[field] for field in PROJECT_POLICY_FIELDS if field in payload}


__all__ = [
    "APPROVAL_POLICY_FIELDS",
    "EXECUTOR_POLICY_FIELDS",
    "EXTRA_ROOT_FIELDS",
    "PROJECT_POLICY_FIELDS",
    "ProjectPolicy",
    "ProjectPolicyError",
    "approval_policy",
    "check_project_policy",
    "effective_policy",
    "executor_policy",
    "inherited_values",
    "path_policy",
    "policy_from_payload",
    "resolved_values",
    "validate_project_policy",
]

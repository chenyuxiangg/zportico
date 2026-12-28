"""ops.deploy：受控部署工具（deploy_release / deploy_status / deploy_rollback）。

设计边界：

- **项目无关**：target 由部署方写在 `/etc/portico-deploy.json`（root 所有），
  插件按会话的 `project_id` 解析出唯一 target；模型不能指定别的项目。
- **不直接碰 docker**：插件只调用 root 所有的白名单脚本
  （默认 `/opt/zportico/scripts/portico-deploy`），脚本自己校验 target/tag、
  加锁、健康检查与回滚。脚本路径与参数都不由模型提供。
- **审批**：三个工具都 `requires_approval=True`。注意 `agent.approval_mode=auto`
  会把审批自动放行，要真正拦住就得配 `manual`（或 partition + 白名单）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from portico.kernel.tooling import ToolResult, ToolSpec
from portico.sdk import PluginBase

PLUGIN_ID = "ops.deploy"

#: JSON Schema 里只做宽松兜底；真正的 tag 规则来自每个 target 的 `tag_pattern`，
#: 并且由 root 侧脚本再校验一次（两处都校验，模型绕不过去）。
TAG_SCHEMA = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
DEFAULT_TAG_PATTERN = r"^v[0-9]+\.[0-9]+\.[0-9]+$"


class Config(BaseModel):
    """`plugins.ops.deploy.config`。"""

    model_config = ConfigDict(extra="forbid")

    #: 默认关闭：没配 target 的部署（容器、开发机）不该凭空多出三个工具。
    enabled: bool = False
    script: str = "/opt/zportico/scripts/portico-deploy"
    #: 白名单文件（root 所有、0644，只含 target 与容器/健康检查参数，不含密钥）。
    targets_file: str = "/etc/portico-deploy.json"
    #: 脚本需要 root（docker / systemctl）；容器内部署时通常改成 false 或直接不启用。
    use_sudo: bool = True
    #: 单次部署（pull + 重建 + 健康检查）的上限。
    timeout_s: float = Field(default=900.0, gt=0)
    #: 脚本输出的兜底上限，防止把整段构建日志灌进上下文。
    max_output_chars: int = Field(default=20000, ge=1000, le=200000)


class DeployError(ValueError):
    """可预期的部署失败：回灌给模型的是人话，不是栈。"""


def load_targets(path: str | Path) -> dict[str, dict[str, Any]]:
    """读白名单文件；结构不对就报清楚，而不是静默变成「没有 target」。"""

    file = Path(path)
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except OSError as exc:
        raise DeployError(f"读不到部署白名单 {file}：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise DeployError(f"部署白名单 {file} 不是合法 JSON：{exc}") from exc
    targets = raw.get("targets")
    if not isinstance(targets, dict) or not targets:
        raise DeployError(f"部署白名单 {file} 里没有 targets")
    cleaned: dict[str, dict[str, Any]] = {}
    for name, target in targets.items():
        if not isinstance(target, dict):
            raise DeployError(f"target {name} 必须是对象")
        cleaned[str(name)] = target
    return cleaned


def resolve_target(
    targets: dict[str, dict[str, Any]], project_id: str
) -> tuple[str, dict[str, Any]]:
    """按会话项目解析唯一 target；没配 / 配重都是显式错误。"""

    if not project_id:
        raise DeployError(
            "无法确定会话所属项目（工具上下文里没有 project_id）；"
            "只有绑定项目的会话才能部署。"
        )
    matches = [
        (name, target)
        for name, target in targets.items()
        if str(target.get("project_id") or "") == project_id
    ]
    if not matches:
        names = "、".join(sorted(targets))
        raise DeployError(
            f"项目 {project_id} 没有配置部署 target（已配置：{names or '无'}）"
        )
    if len(matches) > 1:
        names = "、".join(name for name, _ in matches)
        raise DeployError(f"项目 {project_id} 配置了多个部署 target（{names}），无法自动选择")
    return matches[0]


def check_tag(target_name: str, target: dict[str, Any], tag: str) -> str:
    """按 target 的规则校验 tag；返回去掉首尾空白的值。"""

    value = str(tag or "").strip()
    if not value:
        raise DeployError("tag 不能为空")
    pattern = str(target.get("tag_pattern") or DEFAULT_TAG_PATTERN)
    try:
        matched = re.fullmatch(pattern, value) is not None
    except re.error as exc:
        raise DeployError(f"target {target_name} 的 tag_pattern 不是合法正则：{exc}") from exc
    if not matched:
        raise DeployError(f"tag {value!r} 不符合 target {target_name} 的规则 {pattern}")
    if value.startswith("-"):
        raise DeployError(f"tag {value!r} 非法")
    return value


def _tail(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return "…" + text[-limit:]


class DeployTools:
    """`tool_provider`：把「部署一个已发布的 tag」暴露成三条受控工具。"""

    plugin_id = PLUGIN_ID

    def __init__(self, cfg: Config, *, logger: Any = None) -> None:
        self._cfg = cfg
        self._logger = logger

    # ---------- 工具定义 ----------

    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="deploy_release",
                description=(
                    "把本会话项目的一个已发布 tag 部署到线上（宿主编排：拉镜像/切版本 → 健康检查 → "
                    "失败自动回滚）。只能部署本项目、只能部署已经打过的 tag；执行前需要人工审批。"
                    "宿主原生的 release_dir target 会先用部署机上的 CI 产物建出版本目录（解包 + venv，"
                    "约 1–2 分钟），再切软链；部署 zportico 自己会重启服务，当前回合可能中断，"
                    "重启后用 deploy_status 确认结果。"
                    "若用户只是要发布（合 main / 打 tag），那一步用 git_* 工具，不要用这个。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "tag": {
                            "type": "string",
                            "description": "要部署的 tag，例如 v0.1.24",
                            "maxLength": 64,
                            "pattern": TAG_SCHEMA,
                        },
                        "dry_run": {
                            "type": "boolean",
                            "description": "只校验并打印将要执行的步骤，不改线上",
                            "default": False,
                        },
                    },
                    "required": ["tag"],
                    "additionalProperties": False,
                },
                requires_approval=True,
                timeout_s=self._cfg.timeout_s,
                max_output_chars=self._cfg.max_output_chars,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="deploy_status",
                description=(
                    "查看本项目上一次部署的 tag、容器/服务状态与健康检查结果。"
                    "不确定有没有部署成功时先看这个，不要重复部署。"
                ),
                parameters={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                requires_approval=True,
                timeout_s=60.0,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="deploy_rollback",
                description=(
                    "把本项目的线上版本回滚到上一个部署过的版本（保留的旧容器/旧版本目录）。"
                    "只在明确要回滚时用，不要用它代替 deploy_release。"
                ),
                parameters={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                requires_approval=True,
                timeout_s=self._cfg.timeout_s,
                provider=PLUGIN_ID,
            ),
        ]

    # ---------- 分发 ----------

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        if not self._cfg.enabled:
            raise DeployError("部署工具未启用（plugins.ops.deploy.config.enabled=false）")
        ctx = context or {}
        targets = await asyncio.to_thread(load_targets, self._cfg.targets_file)
        target_name, target = resolve_target(targets, str(ctx.get("project_id") or ""))
        if name == "deploy_release":
            tag = check_tag(target_name, target, str(arguments.get("tag") or ""))
            dry_run = bool(arguments.get("dry_run"))
            return await self._run("deploy", target_name, target, tag, dry_run=dry_run)
        if name == "deploy_status":
            return await self._run("status", target_name, target)
        if name == "deploy_rollback":
            return await self._run("rollback", target_name, target)
        raise KeyError(f"未知的部署工具：{name}")

    # ---------- 子进程 ----------

    def _argv(self, *parts: str) -> list[str]:
        argv = [self._cfg.script, *parts]
        if self._cfg.use_sudo:
            argv = ["sudo", "-n", *argv]
        return argv

    async def _run(
        self,
        action: str,
        target_name: str,
        target: dict[str, Any],
        tag: str = "",
        *,
        dry_run: bool = False,
    ) -> ToolResult:
        parts = [action, target_name]
        if action == "deploy":
            parts.append(tag)
            if dry_run:
                parts.append("--dry-run")
        argv = self._argv(*parts)
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "HOME": "/root" if self._cfg.use_sudo else os.environ.get("HOME", "/tmp"),
        }
        if self._logger is not None:
            with contextlib.suppress(Exception):
                self._logger.info("deploy: %s", " ".join(argv))
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except FileNotFoundError as exc:
            raise DeployError(f"找不到部署脚本：{self._cfg.script}（{exc}）") from exc
        timeout = self._cfg.timeout_s if action != "status" else 60.0
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError as exc:
            with contextlib.suppress(Exception):
                proc.kill()
            raise DeployError(f"部署脚本超过 {timeout:g} 秒未返回，已中止（线上可能仍在执行，先用 deploy_status 确认）") from exc
        stdout = out_b.decode("utf-8", "replace")
        stderr = err_b.decode("utf-8", "replace")
        if proc.returncode != 0:
            # 退出码非 0 时先看脚本的 JSON error；没有 JSON 就把 stderr 带出来
            # （例如 sudo 被 NoNewPrivileges 拒掉——以前这里只会报「没有输出」）。
            detail = ""
            try:
                payload = self._parse(stdout)
                detail = str(payload.get("error") or "")
            except DeployError:
                pass
            detail = detail or _tail(stderr or stdout, 1500) or f"退出码 {proc.returncode}"
            raise DeployError(f"{action} {target_name} 失败：{detail}")
        payload = self._parse(stdout)
        if not payload.get("ok"):
            detail = payload.get("error") or _tail(stderr, 1500) or "脚本报告失败"
            raise DeployError(f"{action} {target_name} 失败：{detail}")
        return ToolResult(value=self._render(action, target_name, tag, payload), meta=payload)

    @staticmethod
    def _parse(stdout: str) -> dict[str, Any]:
        text = (stdout or "").strip()
        if not text:
            raise DeployError("部署脚本没有输出")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            # 脚本约定 stdout 只打一条 JSON；混进别的日志就按最后一行再试一次。
            last = text.splitlines()[-1].strip()
            try:
                data = json.loads(last)
            except json.JSONDecodeError as exc:
                raise DeployError(f"部署脚本输出不是 JSON：{_tail(text, 800)}") from exc
        if not isinstance(data, dict):
            raise DeployError("部署脚本输出的 JSON 不是对象")
        return data

    @staticmethod
    def _render(action: str, target_name: str, tag: str, payload: dict[str, Any]) -> str:
        if action == "deploy" and payload.get("dry_run"):
            return (
                f"dry-run：target={target_name} tag={tag or payload.get('tag')} "
                f"kind={payload.get('kind')}\n{json.dumps(payload.get('plan'), ensure_ascii=False, indent=2)}"
            )
        if action == "deploy":
            if payload.get("scheduled"):
                head = (
                    f"已排入部署 {target_name} {payload.get('tag') or tag}"
                    f"（kind={payload.get('kind')}）"
                )
            else:
                head = (
                    f"已部署 {target_name} {payload.get('tag') or tag}"
                    f"（kind={payload.get('kind')}, 耗时 {payload.get('duration_s', '?')}s）"
                )
            lines = [head]
            prepare = payload.get("prepare") or {}
            if prepare.get("prepared"):
                lines.append(
                    f"版本目录：{prepare.get('release')}（解包 + venv，{prepare.get('duration_s', '?')}s）"
                )
            if payload.get("image"):
                lines.append(f"镜像：{payload['image']}")
            if payload.get("container"):
                lines.append(f"容器：{payload['container']}（{payload.get('container_status', '?')}）")
            if payload.get("health"):
                lines.append(f"健康检查：{payload['health']}")
            if payload.get("note"):
                lines.append(payload["note"])
            if payload.get("previous"):
                lines.append(f"回滚点：{payload['previous']}")
            if payload.get("rollback_hint"):
                lines.append(f"回滚命令：{payload['rollback_hint']}")
            return "\n".join(lines)
        if action == "status":
            state = payload.get("state") or {}
            if not state:
                return f"{target_name} 还没有部署记录。"
            text = (
                f"{target_name} 当前部署：tag={state.get('tag')} "
                f"kind={state.get('kind')} 状态={state.get('status') or '?'} "
                f"时间={state.get('deployed_at')}\n"
                f"容器/服务状态：{payload.get('container_status') or '?'}\n"
                f"健康检查：{payload.get('health') or '?'}\n"
                f"回滚点：{state.get('previous') or '无'}"
            )
            if state.get("error"):
                text += f"\n错误：{state['error']}"
            return text
        if action == "rollback":
            return (
                f"已回滚 {target_name} 到 {payload.get('tag')}"
                f"（{payload.get('container_status', '?')}，健康检查：{payload.get('health')}）"
            )
        return json.dumps(payload, ensure_ascii=False)


class Plugin(PluginBase):
    config_model = Config

    def __init__(self) -> None:
        self._provider: DeployTools | None = None

    async def setup(self, ctx: Any) -> None:
        if not ctx.config.enabled:
            return
        self._provider = DeployTools(ctx.config, logger=ctx.logger)
        ctx.capabilities.provide("tool_provider", self._provider, priority=35)

    async def teardown(self) -> None:
        self._provider = None


__all__ = ["Config", "DeployError", "DeployTools", "Plugin", "check_tag", "load_targets", "resolve_target"]

"""宿主侧 git 的提交身份：缺身份时用 `-c` 内联传入，不写任何配置文件。

背景：v0.1.103 之前服务跑在容器里，git 身份来自 `deploy/gitconfig`（容器入口把它
拷到 `/app/config/gitconfig`，再以 `GIT_CONFIG_SYSTEM` 指过去），所以
`git commit` / `git merge` 一直有 `ZPortico Agent <zportico-agent@localhost>`。

切到宿主原生部署（systemd `User=portico` + `ProtectHome=read-only`）后这层没了：
服务账号的 `~/.gitconfig` 不存在、也写不进去，于是 agent 的 `git_commit` 与
「合并到 main」全部报 `Author identity unknown`。

这里只做一件事：**在确实缺身份时**按次传 `-c user.name/-c user.email`。
不写配置文件的理由——

- 不污染服务账号的 `~/.gitconfig`，部署方以后想换身份不会被我们覆盖；
- 不改仓库 `.git/config`，用户仓库不该被服务写进作者信息；
- 环境变量或 `git config` 已经配好身份时**一点都不干预**（返回空列表）。

默认值沿用容器时代的那个：历史提交里能看到同一个作者，追溯不会断。
"""
from __future__ import annotations

import logging
import subprocess

LOGGER = logging.getLogger(__name__)

#: 兜底身份，与 `deploy/gitconfig` 保持一致。
DEFAULT_NAME = "ZPortico Agent"
DEFAULT_EMAIL = "zportico-agent@localhost"

_TIMEOUT_S = 10


def _git(git_bin: str, args: list[str], *, cwd: str, env: dict[str, str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            [git_bin, *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        # 探测身份失败不该让调用方直接崩：交给 git 自己报错，错误信息更具体。
        return 1, ""
    return proc.returncode, (proc.stdout or "").strip()


def git_identity_args(
    *,
    cwd: str,
    git_bin: str = "git",
    base_env: dict[str, str] | None = None,
    default_name: str = DEFAULT_NAME,
    default_email: str = DEFAULT_EMAIL,
) -> list[str]:
    """缺身份时返回 `["-c", "user.name=…", "-c", "user.email=…"]`，否则返回 `[]`。

    调用方把这些参数放在子命令**之前**（`git -c user.name=… commit …`）。
    判据用 `git var GIT_AUTHOR_IDENT`：git 自己会把环境变量、`user.*` 配置与
    系统配置一起算进去，它成功就说明身份齐了，我们什么都不加。
    """
    env = dict(base_env or {})
    code, _ = _git(git_bin, ["var", "GIT_AUTHOR_IDENT"], cwd=cwd, env=env)
    if code == 0:
        return []

    # 只有一项缺（常见：配了 user.name 没配 user.email）时只补缺的那项。
    _, configured_name = _git(git_bin, ["config", "--get", "user.name"], cwd=cwd, env=env)
    _, configured_email = _git(git_bin, ["config", "--get", "user.email"], cwd=cwd, env=env)
    name = env.get("GIT_AUTHOR_NAME") or configured_name or default_name
    email = env.get("GIT_AUTHOR_EMAIL") or configured_email or default_email
    LOGGER.info("git 身份缺失，本次操作内联使用兜底身份：%s <%s>（%s）", name, email, cwd)
    return ["-c", f"user.name={name}", "-c", f"user.email={email}"]


__all__ = ["DEFAULT_EMAIL", "DEFAULT_NAME", "git_identity_args"]

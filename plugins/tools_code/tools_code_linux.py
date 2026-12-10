"""Linux bash 沙箱：用 bubblewrap 把命令关进命名空间。

约束与 macOS 的 Seatbelt（zgraph-tool-exec）对齐：

- 根文件系统只读挂载（能读工具链，不能改系统文件）；
- 只有会话工作区可写；
- 独立 PID/IPC/UTS/Cgroup 命名空间，`--die-with-parent`；
- 不共享网络（`--unshare-all` 里包含 net）；
- 环境变量清空后只注入 PATH/HOME/TMPDIR/LANG 等最小集合。

bwrap 依赖内核 unprivileged user namespace；容器里通常还要放开 seccomp
或加 SYS_ADMIN（见 docs/docker.md）。找不到 bwrap 时由调用方 fail-closed。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

LINUX_SANDBOX_MODES = ("auto", "bwrap", "none")


def find_bwrap(preferred: str = "") -> str | None:
    """返回可执行的 bwrap 路径；`preferred` 用于自定义安装位置/测试。"""
    if preferred:
        path = Path(preferred).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return None
    return shutil.which("bwrap")


def in_container() -> bool:
    """是否运行在容器里：容器内嵌套命名空间通常不允许重新挂载 /proc。"""
    if Path("/.dockerenv").exists():
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return any(marker in cgroup for marker in ("docker", "kubepods", "containerd", "podman"))


def build_bwrap_argv(
    *,
    bwrap: str,
    workspace: Path,
    command: str,
    env: dict[str, str],
    bash: str = "/bin/bash",
    mount_proc: bool = True,
) -> list[str]:
    """拼出 bwrap 命令行（参数顺序有讲究，见下方注释）。"""
    root = str(workspace)
    argv = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        # 先把 /tmp 换成 tmpfs，再 bind 工作区：工作区若在 /tmp 下也不会被盖住
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        "/",
        "/",
        "--bind",
        root,
        root,
    ]
    if mount_proc:
        argv += ["--proc", "/proc"]
    argv += [
        "--dev",
        "/dev",
        "--chdir",
        root,
        "--clearenv",
    ]
    for key in sorted(env):
        argv += ["--setenv", key, env[key]]
    argv += ["--", bash, "--noprofile", "--norc", "-c", command]
    return argv

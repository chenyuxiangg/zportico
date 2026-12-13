"""Linux bash 沙箱：用 bubblewrap 把命令关进命名空间。

约束与 macOS 的 Seatbelt（zgraph-tool-exec）对齐：

- 根文件系统只读挂载（能读工具链，不能改系统文件）；
- 只有会话工作区可写；
- 独立 PID/IPC/UTS/Cgroup 命名空间，`--die-with-parent`；
- 网络由 `allow_network` 控制（对齐 DSH：沙箱只管文件效果，网络默认共享）；
- 环境变量清空后只注入 PATH/HOME/TMPDIR/LANG 等最小集合。

bwrap 依赖内核 unprivileged user namespace；容器里通常还要放开 seccomp
或加 SYS_ADMIN（见 docs/docker.md）。找不到 bwrap 时由调用方 fail-closed。
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterable
from pathlib import Path

LINUX_SANDBOX_MODES = ("auto", "bwrap", "none")

#: 沙箱里必须遮蔽的宿主机敏感路径（存在时覆盖为空 tmpfs）。
DEFAULT_SECRET_MASKS = ("/data", "/app/config", "~/.ssh")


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
    allow_network: bool = True,
    mask_paths: Iterable[str] | None = None,
) -> list[str]:
    """拼出 bwrap 命令行（参数顺序有讲究，见下方注释）。

    `/data`、`/app/config`、`~/.ssh` 默认以空 tmpfs 遮蔽：工作区可写不代表
    可以读密钥文件。路径不存在时跳过，避免 bwrap 因 mount point 缺失启动失败。
    """
    root = str(workspace)
    argv = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        # bwrap 按参数顺序生效：--unshare-all 含 net，随后的 --share-net 把它还原。
        # 网络在 DSH 里不属于沙箱策略（只有文件效果），这里对齐同一个边界。
        *(["--share-net"] if allow_network else []),
        # 先把 /tmp 换成 tmpfs，再 bind 工作区：工作区若在 /tmp 下也不会被盖住
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        "/",
        "/",
    ]
    for raw in mask_paths if mask_paths is not None else DEFAULT_SECRET_MASKS:
        target = Path(raw).expanduser()
        if target.exists():
            argv += ["--tmpfs", str(target)]
    argv += [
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

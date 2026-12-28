"""Linux bash 沙箱：用 bubblewrap 把命令关进命名空间。

约束与 macOS 的 Seatbelt（zgraph-tool-exec）对齐：

- 根文件系统只读挂载（能读工具链，不能改系统文件）；
- 只有会话工作区（以及项目额外授权的环境区）可写；
- 独立 PID/IPC/UTS/Cgroup 命名空间，`--die-with-parent`；
- 网络由 `allow_network` 控制（对齐 DSH：沙箱只管文件效果，网络默认共享）；
- 环境变量清空后只注入调用方给的最小集合；
- 宿主敏感路径（数据目录、配置目录、~/.ssh）以空 tmpfs 遮蔽。

**挂载顺序**（bwrap 按参数顺序生效，后挂的盖住先挂的）：

1. `--ro-bind / /`：整根先只读可见；
2. `--tmpfs /tmp`：再把 /tmp 换成**可写** tmpfs（必须在 ro-bind 之后，
   否则会被只读根盖回去——线上那个 `Errno 30: Read-only file system` 就是顺序写反）；
3. 遮蔽路径的 tmpfs；
4. 工作区 `--bind`，以及项目额外授权的可写根。

遮蔽路径由 `portico.kernel.sandbox.secret_mask_paths` 从运行期配置推导：
必须遮蔽的路径不存在时直接报错（fail-closed），不再「不存在就跳过」——那会让
遮蔽在换部署形态后静默失效，agent 的 bash 就能读到密钥。

bwrap 依赖内核 unprivileged user namespace；容器里通常还要放开 seccomp
或加 SYS_ADMIN（见 docs/docker.md）。找不到 bwrap 时由调用方 fail-closed。
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterable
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
    mask_paths: Iterable[str],
    optional_mask_paths: Iterable[str] = (),
    extra_write_roots: Iterable[str] = (),
    bash: str = "/bin/bash",
    mount_proc: bool = True,
    allow_network: bool = True,
) -> list[str]:
    """拼出 bwrap 命令行（参数顺序有讲究，见模块 docstring）。

    `mask_paths` 是**必须**遮蔽的宿主敏感路径：路径不存在就抛错（fail-closed），
    不能跳过——跳过等于遮蔽失效。`optional_mask_paths` 允许不存在（如容器里
    根本没有 ~/.ssh），存在才覆盖为空 tmpfs。

    `extra_write_roots` 是项目级额外授权可写的目录：`--ro-bind / /` 已经让
    整个根只读可见（额外**只读**根因此天然可读），可写的那些要再 `--bind`
    成读写。遮蔽优先：落在遮蔽路径里的额外根不会因为 `--bind` 又被打开。
    """
    root = str(workspace)
    masked = {str(Path(raw).expanduser()) for raw in mask_paths}
    masked |= {str(Path(raw).expanduser()) for raw in optional_mask_paths}
    argv = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        # bwrap 按参数顺序生效：--unshare-all 含 net，随后的 --share-net 把它还原。
        # 网络在 DSH 里不属于沙箱策略（只有文件效果），这里对齐同一个边界。
        *(["--share-net"] if allow_network else []),
        # 注意顺序：先只读整根，再把 /tmp 换成可写 tmpfs。
        # 反过来写（先 tmpfs 再 ro-bind / /）会把 /tmp 盖回只读。
        "--ro-bind",
        "/",
        "/",
        "--tmpfs",
        "/tmp",
    ]
    for raw in mask_paths:
        target = Path(raw).expanduser()
        if not target.exists():
            raise ValueError(f"必须遮蔽的路径不存在：{target}")
        argv += ["--tmpfs", str(target)]
    for raw in optional_mask_paths:
        target = Path(raw).expanduser()
        if target.exists():
            argv += ["--tmpfs", str(target)]
    argv += [
        "--bind",
        root,
        root,
    ]
    # 项目级额外授权可写的根：只读根不用管（`--ro-bind / /` 已可读），
    # 可写的要显式再 bind 一次；落在遮蔽路径下的跳过，遮蔽优先。
    for raw in extra_write_roots:
        target = Path(raw).expanduser()
        text = str(target)
        if not target.is_dir():
            continue  # 不存在的路径没有可写的东西，跳过比报错更安全
        if any(text == masked_path or text.startswith(masked_path + "/") for masked_path in masked):
            continue
        if text == root:
            continue
        argv += ["--bind", text, text]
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


__all__ = [
    "LINUX_SANDBOX_MODES",
    "build_bwrap_argv",
    "find_bwrap",
    "in_container",
]

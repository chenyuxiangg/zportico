"""Linux bash 沙箱（兼容导出）。

实现已上移到 `portico.kernel.sandbox_exec`：环境区（`plugins/env`）、tools.code、
tools.jobs 都要用同一份 bwrap 拼装逻辑，放在插件里会形成插件互相 import。
这里保留同名导出，历史 import 路径与测试不受影响。
"""

from __future__ import annotations

from portico.kernel.sandbox_exec import (
    LINUX_SANDBOX_MODES,
    build_bwrap_argv,
    find_bwrap,
    in_container,
)

__all__ = ["LINUX_SANDBOX_MODES", "build_bwrap_argv", "find_bwrap", "in_container"]

"""项目共享环境区（shared env）。

模块边界见 `docs/shared-env.md`：

- `manifest`：`<repo>/.portico/env.toml` 的解析/校验/指纹；
- `adapters`：探测生态并生成缺省计划（python / node / cmake / generic）；
- `service`：环境区布局、代际、锁、attach/status/build/doctor（纯逻辑，命令由插件注入）。
"""

from .manifest import EMPTY, EnvError, LinkSpec, Manifest, StepSpec
from .service import BuildResult, ProjectEnvService

__all__ = [
    "EMPTY",
    "BuildResult",
    "EnvError",
    "LinkSpec",
    "Manifest",
    "ProjectEnvService",
    "StepSpec",
]

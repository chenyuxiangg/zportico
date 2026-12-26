"""版本号的唯一来源。

**这是仓库里唯一写着版本号字面量的地方**，其他地方一律引用：

- Python 运行时：`portico.__version__`（`__init__.py` 从这里 re-export）
- 打包：`pyproject.toml` 用 `dynamic = ["version"]` + `[tool.hatch.version]` 读这个文件
- 前端：`web/vite.config.ts` 读这个文件并注入 `__APP_VERSION__`
- Docker / CI：不再传 `APP_VERSION` 构建参数，镜像里自带本文件的版本

发版流程（见 AGENTS.md）：改这里 → 提交 → `git_merge` → `git_push_main` → `git_tag`。
CI 会校验 tag 与这里一致，不一致直接失败，不会推出错版本镜像。
"""

__version__ = "0.1.130"

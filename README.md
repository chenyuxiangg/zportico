# Portico

只给自己用的大模型网关：微内核 + 插件总线，覆盖模型切换、Token 统计、流式响应、知识管理、记忆管理、任务编排。唯一客户端是自研浏览器端。

- 设计文档：[`docs/design/portico-design-v2.0.html`](docs/design/portico-design-v2.0.html)
- ADE 最小可用方案（含 UI 效果图）：[`docs/design/ade-design-v1.html`](docs/design/ade-design-v1.html)
- ADE 开发计划：[`docs/ade-development-plan.md`](docs/ade-development-plan.md)
- ADE 验收清单与演示脚本：[`docs/ade-acceptance.md`](docs/ade-acceptance.md)
- 开发计划：[`docs/development-plan.md`](docs/development-plan.md)
- 对标 DSH 的差距（v2，含 UI 完全一致路线）：[`docs/gap-analysis-deepseek-harness-v2.md`](docs/gap-analysis-deepseek-harness-v2.md)
- 自研 MVP 范围：[`docs/mvp-scope.md`](docs/mvp-scope.md)
- zgraph（graph_framework）复用评估：[`docs/zgraph-assessment.md`](docs/zgraph-assessment.md)
- zgraph 直接集成方案：[`docs/zgraph-integration.md`](docs/zgraph-integration.md)
- Token 成本治理（窗口/压缩/单轮预算/定价）：[`docs/token-cost.md`](docs/token-cost.md)
- 用量费用计算方案（定价来源/公式/币种/缺价兜底，含内置价目表）：[`docs/usage-cost-plan.md`](docs/usage-cost-plan.md)｜HTML 版 [`docs/usage-cost-plan.html`](docs/usage-cost-plan.html)
- 模型目录裁剪（只展示实测可用的型号）：[`docs/model-catalog.md`](docs/model-catalog.md)
- 线上「只思考不写代码」复盘与生成解耦方案：[`docs/postmortem-2026-12-15-stalled-turn.md`](docs/postmortem-2026-12-15-stalled-turn.md)

## 部署（Docker / Linux）

- Docker：`mkdir -p config data workspaces && docker compose up -d --build`，见 [docs/docker.md](docs/docker.md)
- CI：推送 tag 自动构建镜像并推送阿里云 ACR，见 [docs/ci.md](docs/ci.md)
- 登录鉴权：设置 `PORTICO_AUTH_PASSWORD` 开启，见 [docs/auth.md](docs/auth.md)
- MCP server 与技能：设置页可直接配 MCP、上传/删除技能，见 [docs/mcp-and-skills.md](docs/mcp-and-skills.md)
- Linux bash 沙箱：bubblewrap（`apt install bubblewrap`），找不到时 fail-closed（不注册 bash）
- 沙箱网络：默认放开（`agent.sandbox_network: false` 可关），agent 可在工作区装依赖
- 联网搜索：宿主侧 `web_search` / `web_fetch`，见 [docs/docker.md](docs/docker.md#沙箱网络与开发工具安装)
- macOS 仍用随包 `zgraph-tool-exec`（Seatbelt）

## 快速开始

```bash
uv sync
uv run portico serve            # 默认 127.0.0.1:8787
uv run portico plugin check     # 校验清单、钩子签名、权限与依赖环
uv run portico models probe     # 实测哪些型号真能调，写出可用清单（见 docs/model-catalog.md）
```

PyPI 较慢时可以让 uv 走镜像：`UV_DEFAULT_INDEX=https://mirrors.aliyun.com/pypi/simple uv sync`。

前端开发：`cd web && npm install && npm run dev`（`/api` 代理到网关）；发布时 `npm run build`，产物由 `web.static` 插件同源托管。

## 目录

```text
src/portico/kernel/   微内核：HTTP 承载、插件调度、事件总线
src/portico/sdk/      插件 SDK：PluginBase、@hook、能力与上下文协议
plugins/              内置插件（每个目录含 plugin.toml）
web/                  前端源码（React + TypeScript + Vite）
tests/                内核、插件契约、端到端测试
docs/                 设计文档与开发计划
```

## 分支规范

一特性一分支 `feat/<slug>`、一缺陷一分支 `fix/<slug>`；验证通过后 `git merge --no-ff` 合入 `main`。

## 已知临时方案

- 密钥存储目前使用 0600 权限的本地文件后端，age 加密 / 系统钥匙串计划在 M5 补齐。

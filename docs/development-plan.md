# Portico 开发计划

> 依据：《Portico · 个人大模型网关方案设计》v2.0（2026-12-07），已随仓库存于 `docs/design/portico-design-v2.0.html`
> 仓库：<https://github.com/chenyuxiangg/zportico>
> 计划版本：v1.0（2026-12-07）
> 对标分析：<https://github.com/deepseek-ai/deepseek-harness> 的差距见 `docs/gap-analysis-deepseek-harness.md`

## 1. 起点与前提

- GitHub 上的 `zportico` 目前是**空仓库**（页面显示 "This repository is empty"），没有可拉取的历史代码，开发从零开始。
- 当前开发环境里 git 的 smart-HTTP 端点不可达（握手被中断，SSH 无密钥），因此**先在本地提交与合并**；推送需要凭据或在你的环境执行（见 §8）。
- 设计文档是唯一事实来源。本文只做拆解、排期与取舍记录（§7），不重新设计架构。

## 2. 技术基线

| 项 | 选择 |
|---|---|
| 语言 / 运行时 | Python 3.11+；`uv` 管理虚拟环境，`uv.lock` 锁定版本与哈希 |
| 内核 | FastAPI（ASGI）+ Pluggy（钩子发现与校验）+ Pydantic v2（配置与协议模型） |
| 模型层 | LiteLLM SDK，仅作为 `llm.litellm` 插件接入，不使用其 Proxy |
| 存储 | SQLite（WAL）为主；LanceDB（M2）、DuckDB（M5）按需引入 |
| 前端 | React + TypeScript + Vite + Tailwind CSS；构建产物由 `web.static` 插件同源托管 |
| 目录 | `src/portico/{kernel,sdk}`、`plugins/<name>/`、`web/`、`tests/`、`docs/` |
| 运行时数据 | `~/.portico/`（配置、密钥、SQLite、向量库、原始文档、日志） |

## 3. 分支与合并规范

1. **一特性一分支**：`feat/<slug>`；**一缺陷一分支**：`fix/<slug>`。分支从 `main` 切出，合并前先同步 `main`（`git fetch origin && git rebase origin/main`）。
2. **验证通过才合并**：合并前必须满足 §6 的质量门；未通过不合并、不删除分支。
3. **合并方式**：`git merge --no-ff <branch>` 合入 `main`，保留特性分支历史；合并后删除分支。
4. **提交信息**：纯文本五要素，不用 markdown。依次写清五项：类型（`Feature` / `Bug`）、本次修改详细说明（一句话）、测试用例说明、测试报告、遗留问题。不加 `feat:` / `fix:` 前缀，不用表格、加粗、列表与代码块；先把信息写进文件，再用 `git commit -F <文件>` 提交。分支自身的提交与合并提交都用同一格式。
5. **仓库引导例外**：仓库为空，没有可分支的历史，`M0-0`（骨架、依赖、设计文档、本计划）直接作为 `main` 的初始提交。除此之外所有代码改动都走分支。
6. 集成阶段发现的问题按缺陷处理：每个问题一个 `fix/` 分支，复现测试先失败、修复后通过，再合并。

## 4. 里程碑与任务拆解

工期为设计文档给出的单人投入估算，仅作参考。任务按依赖排序，括号内是分支名。

### M0 最小闭环（设计估算 4–6 天）

| 任务 | 交付 | 依赖 | 验证 |
|---|---|---|---|
| M0-0 仓库引导（`main` 初始提交） | `pyproject.toml`、`uv.lock`、README、设计文档、本计划 | — | `uv sync` 成功 |
| M0-1 微内核（`feat/kernel`） | 规范类型、钩子管道、插件管理器、能力注册表、事件总线、配置 / 密钥 / 存储、请求管线、`PluginHarness`、CLI | M0-0 | `tests/kernel` 全绿 |
| M0-2 流式编码（`feat/stream-sse`） | `stream.sse`：SSE 帧、递增事件 ID、心跳、环形缓冲与回放 | M0-1 | 契约测试 |
| M0-3 模型适配（`feat/llm-litellm`） | `llm.litellm`：规范 → 厂商、流式归一、usage、embed、caps | M0-1 | 契约测试 + 本地假 OpenAI 端点集成 |
| M0-4 路由（`feat/router-priority`） | `router.priority` + 模型注册表（别名 → 部署）、能力过滤 | M0-1 | 契约测试 |
| M0-5 计量（`feat/meter-sqlite`） | `meter.sqlite`：用量落库、成本、日汇总、估算兜底 | M0-1 | 契约测试 |
| M0-6 原生接口（`feat/api-v1`） | `api.v1`：会话 / 消息、`POST /chat/stream`、models、plugins、usage | M0-1～M0-5（经能力注册表解耦，单测用 harness 假实现） | 契约测试 + 集成测试 |
| M0-7 客户端（`feat/web-chat`） | React + TS + Vite 对话页；`web.static` 同源托管 | M0-6 | `vite build` + Playwright 冒烟 |
| M0-8 集成修复（`fix/*`） | 集成阶段暴露的缺陷，逐个分支处理 | 上述 | 复现测试 + 回归 |

**M0 验收（§13）**：浏览器里能流式对话；刷新后历史还在；点"停止"能取消上游；禁用 meter 插件后对话照常。

### H 机制层：向 agent harness 靠拢（2026-12-09 定，优先于 M1–M5）

项目最终形态是一个 **agent harness**（对标 <https://github.com/deepseek-ai/deepseek-harness>）：
模型、工具、技能、会话、沙箱都做成插件，同一个运行时驱动多种控制面。
差距分析见 `docs/gap-analysis-deepseek-harness.md`。

本轮只做**机制层**（内核该怎么做），能力层（知识、记忆、编排等）暂不管。
机制层里 `1.4 插件图解析与 profile 分层`、`1.6 多控制面（ACP / headless）` **延后**，
其余全部落地，顺序按依赖排：

| 任务 | 交付 | 依赖 | 验证 |
|---|---|---|---|
| H-1 会话事件流（`feat/session-event-stream`） | 事件流只追加落库（`session_events`）、每轮 turn 上下文、按 turn 回放接口 | M0 | 契约测试 + 端到端 |
| H-2 上下文压缩（`feat/context-compaction`） | 压缩插件：按 token 预算裁剪历史、溢出恢复、被裁内容留痕 | H-1 | 契约测试 |
| H-3 工具运行时与审批（`feat/tool-runtime`） | 工具注册表、参数 schema 校验、执行与结果回填、人工审批挂起 | H-1 | 契约测试 + 审批回合端到端 |
| H-4 配置平面（`feat/config-plane`） | 设置页：厂商与别名可视化编辑、配置写入路径唯一、请求级配置与凭证 | H-1 | 契约测试 |
| H-5 机制层细节（`feat/*`） | 类型化 ID、工具结果外置（spill）、文件上下文事件门、增量 Markdown 渲染 | H-2、H-3 | 契约测试 |

**依赖理由**：H-2 的裁剪留痕、H-3 的审批挂起（一个 turn 要跨请求存活）、
H-4 的请求级配置都要挂在事件流上，所以 H-1 是地基。
**破坏性变更预警**：H-1 落地后 `messages` 的写入路径与「会话详情」接口语义会变，
先让事件流只追加、不改读路径，稳定后再把 `messages` 降级为事件流的物化视图。

### M1 对话体验完整（4–6 天）

| 任务 | 交付 |
|---|---|
| `feat/auth-session` | 单用户登录、会话 Cookie、CSRF 头与 Origin 校验、命令行长令牌 |
| `feat/tools-approval` | `tool_provider` 能力、工具调用状态机、确认卡片与"本会话始终允许" |
| `feat/attachments` | ✅ 上传流式落盘（`POST /sessions/{id}/attachments`，裸字节 + 边收边算 sha256）、大小 / 类型限制（默认 32 MiB，可配）、图片进多模态请求（data URL + `required_caps=vision`）、文本附件内联进 prompt、其它走 `file` 分段、图片按「最近优先」预算 offload、会话删除连带清盘、收件箱排队消息保留附件 |
| `feat/stream-resume` | 断线续传：重连宽限窗口、`Last-Event-ID`、`stream_expired` |
| `feat/failover` | 健康检查、熔断、退避重试、首字节前透明故障转移 |
| `feat/policy-budget` | 预算预检 / 提交、软硬阈值、reject / downgrade / cancel、告警 |
| `feat/ratelimit-local` | 每入口限流（并发槽已在 M0 内核） |
| `feat/context-portable` | 跨厂商上下文可移植化（剥离 reasoning、call_id 规范化、多模态降级、系统提示词搬运、重新计数） |
| `feat/trace-sqlite` | 请求级追踪与时间线 |
| `feat/events-push` | `GET /events` 服务端推送 + `notify.webpush` 站内推送 |
| `feat/chat-ux` | 前端：重新生成 / 编辑 / 分支、对比模式、引用与推理展示、工具卡片 |

**M1 验收**：断网后能续传；未批准的工具不会被执行；主模型不可用时自动切到备用；超预算时拒绝或降级。

### M2 知识（4–6 天）

`feat/kb-indexer`（解析 / 分块 / 向量化 / 增量）、`feat/kb-lancedb`（向量库）、`feat/kb-fts`（SQLite FTS5 关键词）、`feat/kb-hybrid`（向量 + 关键词 RRF 融合）、`feat/kb-rerank`（本地 cross-encoder）、`feat/kb-inject`（自动判定、注入与引用）、`feat/skills`（Agent Skills 渐进披露）、`feat/web-knowledge`（上传、来源与索引状态、检索调试器、文档查看器、黄金集评测）。

**M2 验收**：上传文档后对话能引用到正确来源；检索调试器能看到召回与分数；关闭 `kb.inject` 后对话不受影响。

### M3 记忆（4–6 天）

`feat/memory-store`（SQLite + 向量）、`feat/memory-extract`（异步抽取、去重、冲突处理）、`feat/memory-recall`（混合打分、稳定注入）、`feat/memory-working`（会话窗口与压缩）、`feat/web-memory`（搜索、筛选、编辑、删除、溯源）。

**M3 验收**：跨会话记住偏好；错误记忆可纠正并保留历史；注入顺序稳定，缓存命中率不下降。

### M4 编排（5–7 天）

`feat/orch-langgraph`（持久化执行、检查点、崩溃恢复）、`feat/workflows-yaml`（数据驱动工作流与节点类型）、`feat/triggers-cron`、`feat/human-approval`（人工确认暂停 / 恢复）、`feat/notify-webpush`、`feat/web-tasks`（列表、节点时间线、日志、审批、取消）。

**M4 验收**：定时任务能跑通，中途杀掉进程后能恢复；人工确认可暂停与恢复；花费可按任务归因。

### M5 平台化与加固（按需）

`feat/usage-dashboard`、`feat/plugin-console`（界面启停与配置表单）、~~`feat/mcp-host`~~（已完成：界面配置 + `tools/list` 发现，见 [mcp-and-skills.md](mcp-and-skills.md)）、`feat/trace-otel`、`feat/tools-sandbox`、`feat/pwa-webpush`、`feat/endpoint-compat`（OpenAI / Anthropic / Responses 兼容入口，默认关闭）、`feat/secrets-hardening`（age / 系统钥匙串）、`feat/backup-restore`（备份与恢复演练）。

**M5 验收**：插件可在界面上启停与改配置；外部 MCP 工具可被模型调用；代码类工具在沙箱里执行。

## 5. 插件契约（M0 开发时遵循）

**清单** `plugins/<dir>/plugin.toml`：

```toml
[plugin]
id = "stream.sse"            # 全局唯一，点分命名
name = "Stream SSE"
version = "0.1.0"
api = "1"                    # 内核 API 主版本，不匹配拒绝加载
entry = "portico_stream_sse:Plugin"
provides = ["stream_encoder"]        # 声明提供的能力
requires = []                         # 依赖的能力（由配置绑定到实现）
depends = []                          # 强依赖插件
optional = []                         # 存在则启用
isolation = "inproc"
permissions = ["storage:sqlite", "secrets:read", "network:none"]

[hooks]
on_stream_event = { priority = 50, fail = "open", timeout_ms = 100 }
```

**钩子**（优先级数值越小越先执行；除 `on_route` 为 first-result 外均按优先级串行）：

| 钩子 | 时机 | 默认超时 | 默认失败策略 |
|---|---|---|---|
| `on_startup` / `on_shutdown` | 内核启停 | 无 | 启动失败仅该插件 failed；关闭 fail-open |
| `on_request` | 进入模型层前 | 2 s | 由清单声明：鉴权 / 预算用 `fail = "closed"`，其余 open |
| `on_llm_pre` | 路由前，上下文装配 | 300 ms | open（超时跳过并记降级） |
| `on_route` | 选出部署 | 200 ms | open（失败取第一个候选） |
| `on_stream_event` | 每个流事件 | 100 ms | open（异常计数） |
| `on_llm_post` | 响应完成 | 2 s | open（错误进死信队列） |
| `on_error` | 任意阶段出错 | 1 s | open |

**能力**（M0 相关）：`llm_provider`、`router`、`meter`、`stream_encoder`、`endpoint`、`tracer`（可选）。插件只按能力取依赖，不 import 其他插件的实现。

**事件**：`request.started`、`request.finished`、`llm.chunk`、`llm.completed`、`llm.attempt_failed`（本计划新增，用于失败尝试记账）、`usage.recorded`、`conversation.turn_completed`、`plugin.error`、`plugin.state_changed`。

**约定**：错误体统一 `{error: {code, message, request_id}}`；SSE 帧为 `id:` / `event:` / `data:` 三行加空行，空闲发 `: ping`；清单 `[hooks]` 声明集合必须与代码里 `@hook` 标记一致；`provides` 必须在 `setup` 中通过 `ctx.capabilities.provide` 真正注册。

## 6. 质量门（合并前必须满足）

1. `uv run pytest` 全绿；新增 / 变更插件必须带契约测试（`tests/plugins/<id>/`），用 `PluginHarness` 脱离真实厂商验证。
2. 涉及线上协议或接口的改动：更新 Pydantic 模型 → 重新生成 OpenAPI → 前端类型同步（`npm run gen:api`）。
3. 涉及插件清单的改动：`portico plugin check` 通过（清单、钩子签名、权限、依赖环）。
4. 里程碑验收：M0 用 `tests/e2e/` 冒烟（假厂商提供方 + 真实 ASGI 管线），前端用 Playwright 冒烟。
5. 没有厂商密钥时，用 `tests/fixtures/plugins/llm_fake` 验证全链路；真实厂商验证由你在本地补。

## 7. 与设计文档的取舍记录

| 项 | 文档 | 本计划 | 理由 |
|---|---|---|---|
| `resolve_endpoint` 钩子 | 列为钩子 | 用 `endpoint` 能力的 `routes()` 挂载实现 | 路由挂载已覆盖该职责，少一层间接 |
| `on_request` 失败策略 | 按插件类型描述 | 由清单 `fail` 字段显式声明 | 策略显式可校验；`fail = "closed"` 的插件不参与自动熔断，避免鉴权被熔断后裸奔 |
| 密钥存储 | 系统钥匙串或 age 加密文件 | M0 用 0600 权限的本地文件后端，age / 钥匙串留到 M5 | 先打通；已在 README 标注为临时方案 |
| 断线续传 | 断连立即取消上游 + 环形缓冲续传 | M0：断连立即取消，重连回放已产生事件并以 `cancelled` 结束；M1 加重连宽限窗口与显式停止接口 | 两条要求存在张力，先按成本优先落地，宽限窗口在 M1 补齐 |
| 故障转移 | M1 交付 | M0 内核预留尝试循环，默认 `max_attempts = 1` | 保持 M0 最小闭环 |
| 前端组件库 | Tailwind + shadcn/ui | M0 只用 Tailwind，shadcn/ui 在 M1 引入 | 减少 M0 前端依赖面 |
| 上下文注入块 | 示例用 `with_system_block` | 请求上新增 `system_blocks`（具名、稳定排序），适配器负责落到厂商的 system 位置 | 让"注入顺序稳定、命中提示缓存"可被测试 |
| 路由规则语义 | `routing.rules` 的 `use` 指向别名 | 规则命中即以规则为准（策略级高于请求级），可切到与请求别名不相交的别名；该别名下没有满足 `required_caps` 的部署时回退默认排序 | 否则文档里 `task: memory.extract → cheap` 这类规则在别名不相交时永远不生效 |
| 计量汇总形状 | 未定义 | `meter.summary()` 返回 `{group_by, filters, totals, groups[]}`；`api.v1` 的 `/usage` 映射为 `{items, totals}` | 两个插件并行开发时靠契约测试对齐，集成时补了兼容与回归测试 |
| 续传标识 | 帧里没有 `generation_id` | `session.started` 事件下发 `generation_id`，响应头同时给 `X-Portico-Generation-Id` | 客户端续传必须命中服务端的生成缓冲 |
| LiteLLM 出网 | 清单声明 `network:egress` 白名单 | M0 仅为声明性约束：LiteLLM 用自己的 HTTP 客户端，不经过 `ctx.http`，内核的出网守卫拦不到 | 留到 M5 与"沙箱 / 网络策略"一起加固 |
| 取消时的界面用量 | 停止后已产生的 token 照常记账 | 计量侧会估算并落库；但流被取消时响应里没有 usage 事件，界面显示 0 | M1 用 `GET /events` 推送 `usage.recorded` 回填界面 |
| 插件启停入口 | CLI 与管理接口 | M0 的 CLI 只有 `plugin list` / `plugin check`；启停走 `POST /plugins/{id}/enable|disable`（或改配置） | 避免 CLI 用 PyYAML 重写用户配置导致注释丢失 |

## 8. 仓库同步与推送

- 规则：每次开工先 `git fetch origin && git pull --rebase`；合并前再同步一次 `main`。
- 现状：仓库为空且当前环境无法访问 git 端点，因此本次全部提交与合并都在本地 `main` 完成，尚未推送。
- 推送方式（任选）：提供 GitHub 令牌（PAT，`repo` 权限）由我推送；在你的环境执行 `git push -u origin main` 与各特性分支；或配置 SSH 部署密钥。

## 9. 进度

### M0（已完成，2026-12-07）

- [x] M0-0 仓库引导（`main` 初始提交）
- [x] M0-1 微内核（`feat/kernel`）
- [x] M0-2 流式编码（`feat/stream-sse`）
- [x] M0-3 模型适配（`feat/llm-litellm`）
- [x] M0-4 路由（`feat/router-priority`）
- [x] M0-5 计量（`feat/meter-sqlite`）
- [x] M0-6 原生接口（`feat/api-v1`）
- [x] M0-7 客户端（`feat/web-chat`，含 `web.static`）
- [x] M0 验收（`feat/e2e-m0-smoke` + 浏览器冒烟）

集成阶段发现并修复的缺陷（各一个分支）：

- `fix/api-v1-usage-groups`：用量接口兼容 `meter` 能力的 `groups` 形状
- `fix/resume-generation-id`：`session.started` 下发续传标识
- `fix/kernel-startup-idempotent`：内核 `startup()` 幂等
- `fix/cli-imports`：命令行导入路径与 `-c` 参数位置

M0 验收结果：`pytest` 168 项通过；`ruff` 无告警；`portico plugin check` 全部通过；
真实端口上的端到端测试验证"流式对话、刷新后历史还在、断开即取消上游、禁用 meter 后对话照常"；
无头 Chromium 里验证了流式渲染、点"停止"、刷新后历史仍在、无控制台报错。
真实厂商尚未验证（需要 API Key）。

### 多厂商接入（2026-12-09）

- `feat/llm-litellm-minimax`：插件清单放行 MiniMax 的密钥与出网域名
- `fix/secrets-empty-value`：密钥文件里的空值算「没配」，不再变成字符串 "None" 发给厂商
- `fix/llm-litellm-missing-secret`：某个厂商没配密钥时只跳过那个厂商，不再让整个插件启动失败
- `fix/litellm-minimax-usage`：MiniMax 也是 OpenAI 兼容端点，流式请求带上 `include_usage` 才回真实 token
- `feat/hot-reload`：密钥与模型表支持热生效（密钥文件按指纹重读 + 重载插件 / 重读注册表）
- `feat/web-reload-button`：顶栏加「重载」按钮，改完密钥不用敲命令行
- `feat/llm-catalog`：模型目录按厂商动态发现，带功能分类与免费标记

多厂商接入后的实测：`pytest` 195 项通过；`ruff` 无告警；`portico plugin check` 全部通过；
MiniMax（订阅 Key）与智谱 GLM（标准 Key）各型号均已实测可流式调用，
目录里发现但没写进 `models.yaml` 的型号（如 `zhipu/glm-4.6v`）也能直接选用。

### 机制层 H（2026-12-09 起，转向 agent harness）

- [x] H-1 会话事件流（`feat/session-event-stream`、`feat/session-event-stream-request-side`）：
      事件流只追加落库（`session_events`），每轮记 turn 上下文，事件 seq 与 SSE 帧 id 对齐；
      `GET /sessions/{id}/events` 与 `GET /sessions/{id}/turns/{turn_id}` 两个接口；
      管线在 on_llm_pre 之后发 `request.bound`，请求侧（系统块、工具定义、路由结果、
      消息条目）一并留痕；界面顶栏有「对话 / 事件流」切换，展开某轮可看完整事件与请求摘要
- [x] H-2 上下文压缩与溢出恢复（`feat/context-compaction`、`fix/compaction-token-estimate`）：
      新增 `context.compaction` 插件与内核契约 `kernel/compaction.py`；
      压缩是可选能力（`context_compactor`），没装插件时管线行为不变；
      两种触发——`pressure`（预估超窗口 75% 就裁）与 `context-overflow`
      （上游确认溢出，裁得更狠并**最多重试三次**，每次按当前实际量递减收敛）；
      裁剪只动请求的 items，系统块与工具定义原样保留，工具调用与结果强制成对；
      单条消息比整个窗口还大时截断其正文（只截文本）；被裁内容只写事件流
      （`context.compacted`）不进模型；token 估算按真实厂商口径标定（中文字 0.60 token）
- [x] H-3 工具运行时与审批门（`feat/tool-runtime`、`feat/approval-no-expiry`）：
      内核 `kernel/tooling.py` 契约 + `tool_runtime` 插件（注册表、参数 schema 校验、执行与结果回填）；
      管线工具循环；api.v1 的工具条目与审批端点；前端审批卡片与恢复流；
      审批不设过期时间（`expired` 只表示被新消息顶掉的悬空调用）
- [x] H-4 配置平面（`feat/config-plane`）：
      内核写入器 `kernel/settings.py` 是三个 YAML 的唯一写入口——先写 `.staged` 用真实读取路径
      （`load_config` / `ModelRegistry.load`）复核，通过才备份 `.bak` 再原子替换；密钥 0600 原子写、
      不做备份；api.v1 的 `/settings` 系列端点（脱敏快照、改厂商、改别名、写删密钥、apply），
      写端点加同源校验（Host 必须回环、带 Origin 必须同源）；
      前端设置页：厂商 / 别名 / 密钥可视化编辑，保存后如实显示写入路径、备份与重载结果；
      请求级配置与凭证：规范请求新增 `deployment_override` 与 `credentials`，
      凭证只接受 `${secret:NAME}` 引用、服务端解析成 `SecretStr`，明文不进事件流与日志
- [ ] H-5 机制层细节（类型化 ID / 工具结果外置 / 文件上下文事件门 / 增量 Markdown 渲染）

H-1 实测：存量库上增量迁移生效；一次 MiniMax-M4 的生成在事件流里留下 9 条事件
（含 3 条推理增量、正文、usage、end），按轮次回放 seq 连续且与 SSE 帧 id 一一对应。
推理内容只在事件流留痕，消息表仍只存正文。请求侧摘要记着这一轮模型实际收到的
系统块、工具定义、路由结果与消息条目（含 on_llm_pre 钩子注入的内容），上下文注入可审计。

H-4 实测：全部在隔离网关上做（独立 `PORTICO_CONFIG`、独立 `data_dir`、端口 8799，
不碰 `~/.portico` 的真实配置）。默认别名与「请求级覆盖 + 请求级凭证」各完成一次
智谱 `glm-4.7` 的真实生成；明文凭证与未配置的密钥名返回 400、跨站 Origin 返回 403；
事件流只留 `credential_providers` 厂商名，响应体与事件流都不含密钥明文；
会话上记的别名不被请求级覆盖改掉。界面验收：设置页厂商 / 别名 / 密钥三块渲染正常，
两次保存都返回写入路径、备份位置与重载结果；磁盘上原文件被改写而 `.bak` 保留手写注释，
密钥文件仍 0600；写入重载后真实调用仍通。

H-4 遗留收敛（`feat/config-plane-followups`）：priority 越界在写入器与设置页两处拦截
（0–1000000，清空回默认 100，前端拦在提交前、网关返回 400 且原文件字节不变）；
新增 `GET /settings/raw` 原文预览——读也要回环 + 同源，`secrets.yaml` 永不预览，
键名带 key / secret / token / password 的值与 `api_keys` / `credentials` 段内的值一律盖掉，
`${secret:NAME}` 引用原样保留；请求级覆盖扩 `timeout_s` 与 `vendor` 透传字段；
前端新增会话级覆盖面板（按会话 id 存本地，未建会话先存暂存键、会话创建后迁移）。
隔离网关实测：原文预览保住手写注释且明文 key 不外泄；界面发起的真实调用在事件流留下
`timeout_s: 30.0`、`request_vendor: {'enable_thinking': False}`、`credential_providers: ['zhipu']`。
遗留：保存仍会冲掉手写注释（原文件留 `.bak`，预览只让人改之前看得见）；其余写端点的鉴权
留给 M1 `auth-session`；顶栏在窄于 1280 的窗口仍可能横向溢出。

### 后续

- [ ] M1 对话体验完整
- [ ] M2 知识
- [ ] M3 记忆
- [ ] M4 编排
- [ ] M5 平台化与加固

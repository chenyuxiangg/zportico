# 对标 deepseek-harness 的差距分析 v2（机制层 + UI 完全一致）

> 参照：<https://github.com/deepseek-ai/deepseek-harness>（`master`，MIT；核对时远端 `da0d984`）
> 实际清点对象：桌面端内置运行时 **0.2.2-rc.5**（`/Applications/DeepSeek Harness.app` 的 `app.asar`，335 个 npm 包，含全部 `src/` 与文档）
> 被评估：Portico `main` @ `1f7ad15`（79 次提交，2026-12-07 → 2026-12-09）
> 核对时间：2026-12-09
> 上一版：`docs/gap-analysis-deepseek-harness.md`（2026-12-09，只覆盖机制层）

## 0. 结论先说

**机制层**：H-1 ～ H-4 把上一版列的 P0/P1 主体（会话事件流、压缩、工具审批、配置平面）补齐了，这是实打实的进度。但对标 DSH 的 20 个机制域，**没有 1 个达到 DSH 等价完整，约 8 个部分、6 个基本为空**。缺的不是零散功能，而是两块地基：

1. **Agent runtime**：turn/step 状态机、durable inbox、steering、tool executor、sandbox、subagent、workflow、schedule；
2. **Client runtime**：客户端插件模块、116 个 slot、typed Remote、session projection、workspace/terminal/files 服务。

**UI 层**：DSH Web 不是"一个 React 应用"，而是 **70 个客户端包 / 19.4 万行（0.2.2 口径；GitHub master 复核为 81 个包 / 22.2 万行，见 §1.4）/ 116 个 slot / 约 34 个可见表面 / 8 种语言**。Portico 是 **1 个单页应用 / 4,365 行非测试代码 / 3 个视图 / 0 个 slot / 1 种语言**。

| 口径 | DSH | Portico | 覆盖率 |
|---|---|---|---|
| 可见表面 | 约 34 个（3 个主面板 + 9 类右栏 + 5 个设置分区 + …） | 3 个视图 + 审批卡片 | **约 10%** |
| 客户端 UI 代码 | 193,601 行（0.2.2 口径；master 221,902） | 4,365 行 | **约 2.0%** |
| 设计 token | 236 个分层 token + 180 条字体声明 | 11 个颜色变量 + 17 处硬编码色值 | **约 0%** |
| 国际化 | 8 种语言、约 2,700 个 key | 硬编码简体中文 | **0%** |
| slot 扩展点 | 116 个声明 | 0 | **0%** |

**如果"UI 完全一致"是硬指标，自研像素级复刻是负期望。** 这不是改 Tailwind 主题能解决的：DSH 的 UI 是它 Host 协议、会话投影和客户端插件系统的投影，复刻 UI 等价于复刻大半个 DSH。真正理性的选择是 B 或 C/D：

- **B｜复用 DSH 客户端**：Portico 实现 DSH 的 Host 协议，UI 直接用 DSH 的客户端包；保留 Portico 内核，但架构向 DSH 靠拢。到 T0/T1 约 3–4 个月，到完整一致约 6–9 个月（单人 + AI 辅助）。
- **C/D｜让 DSH 当宿主**：Portico 降为 DSH 的模型提供方（或一个 LLM adapter 插件），UI 直接就是 DSH。**2–4 周出原型，1–2 个月产品化**，UI 100% 一致，代价是 Portico 不再是独立的 agent harness。

**A｜自研复刻**（保持现有内核 + 自己写一套 DSH 等价 UI）只有在"Portico 必须保留自有内核、且能接受长期追平上游"时才成立；传统工程估算 18–24 人月，AI 辅助也难低于 9–14 个月，而且永远落后一个 rc 版本。

---

## 1. 口径与参照物

### 1.1 DSH 侧

- 清点对象是**装在你机器上的 0.2.2-rc.5**，不是 GitHub `master` 的最新快照。`master` 比这个版本更新，且 DSH 以高频 rc 的节奏发版——**"完全一致"的目标本身在移动**。
- 335 个 npm 包 / 481,480 行 `src`（TS/TSX/JS，另 30,673 行 CSS）；按功能域分 20 组，详见附录。
- 其中客户端相关 **70 个包**（62 个 `dsh-client-ui-*` + 8 个客户端基础设施），UI 源码 **193,601 行**；GitHub master 复核为 81 个包 / 221,902 行（见 §1.4）。
- 关键数字：63 种会话事件、会话格式 v4（v0→v4 四段迁移）、25 个模型可见工具（29 个 `dsh-tool-*` 包）、5 个发行 profile（web / headless / acp / sdk / sdk-minimal）、116 个 slot 类型、8 种 locale、236 个主题 token。

### 1.2 Portico 侧

- 生产代码 9,851 行 Python（kernel 4,937 / SDK 177 / CLI 76 / plugins 4,661），Web 4,365 行非测试代码（含测试 5,270）。
- 8 个插件、31 条自有路由、7 张业务表 + 迁移账本、3 个 SQLite 库。
- `pytest` **399 项通过**（17 秒），`ruff` 干净，`tsc --noEmit` 干净，`portico plugin check` 8/8 通过。
- 已有：多厂商 LiteLLM 适配、路由、模型目录、计量、SSE、事件流、压缩、工具运行时 + 审批、配置写入器与设置页。

### 1.3 两个容易混淆的计数

- 上一版说 DSH "55 个插件包"；这次清点是 **335 个 npm 包**。两者不冲突：335 里包含 Host、API controller、util、客户端包和 experimental 包；按 DSH 自己的分层，核心插件包 181 个、产品表面包 116 个、可选/实验包 38 个。
- Portico 的 "8 个插件"也不是 8 个功能模块：`api.v1` 一个插件就承担了 1,859 行、30 条路由、会话/消息/事件/设置/工具/审批/用量七类职责。**Portico 是"一个胖 API 插件 + 七个薄插件"**，和 DSH 的"每个能力一个包"不是同一种粒度。

### 1.4 master 复核（2026-12-09 补）

分析主体用的是桌面端内置的 0.2.2-rc.5。写完后拉取了 GitHub `master` 做对照：

| 口径 | 0.2.2-rc.5（桌面端） | `master` @ `da0d984`（0.2.3-alpha.4） |
|---|---|---|
| 客户端包 | 70（62 UI + 8 基础设施） | **81（67 UI + 14 基础设施）** |
| 客户端源码 | 203,953 行（UI 193,601 + 基础设施 10,352） | **238,743 行（UI 221,902 + 基础设施 16,841）** |
| 共享底座 | 不在安装包里（`ui-primitives` / `ui-slots` / `client-store` / `ui-dockkit` / `client-web`） | 已在仓库内（新增 `ui-primitives` 20k 行、`ui-dockkit` 5.5k 行、`ui-react` / `ui-responsive` / `ui-session-panel` / `ui-session-status` 等） |
| 主题 token | 236（82 static + 132 alias + 22 specific） | **239（82 + 135 + 22）** |
| locale 文件 | 560 | **636** |

结论：**master 比安装版更大，UI 代码倍率从约 44× 升到约 51×**。所以本文的差距判断不是"高估"，而是偏保守；路线与工作量估算仍成立（master 多出的主要是共享底座与新增表面，不会改变量级）。master 新增了 `ui-session-panel` / `ui-session-status` / `ui-responsive` / `ui-connector-account` 等包，可见表面可能从 34 增至 35–40，本文仍按保守的 34 计。

---

## 2. 当前进度账

### 2.1 已完成

| 里程碑 | 交付 | 状态 |
|---|---|---|
| M0 | 微内核、SSE、LiteLLM、路由、计量、api.v1、Web 对话、E2E | ✅ 2026-12-07 |
| H-1 | `session_events` 只追加、turn 上下文、按轮回放、请求侧留痕 | ✅ |
| H-2 | 压缩契约 + `context.compaction`（裁剪、溢出重试、单条截断） | ✅ |
| H-3 | `tool_runtime`（注册表、JSON Schema 校验、审批、结果回填）+ 审批卡片 | ✅ |
| H-4 | 单一配置写入器、设置页、请求级配置/凭证、同源校验 | ✅ |
| H-5 | 类型化 ID / spill / 文件上下文事件门 / 增量 Markdown | ❌ 未开始 |

上一版差距分析列的 6 项机制（1.1 事件流、1.2 压缩、1.3 工具、1.4 插件图/profile、1.5 配置平面、1.6 多控制面）里：**1.1 / 1.2 / 1.3 / 1.5 已落地**，1.4 与 1.6 按计划延后，1.7 的细节基本未动。

### 2.2 现状截图

![Portico 当前界面](assets/portico-ui-2026-12-09.png)

界面是：左侧 288px 会话列表 + 顶部工具条 + 中间消息流 + 底部纯文本输入框；三个视图（对话 / 事件流 / 设置）靠组件状态切换，没有路由、没有右侧栏、没有主题、没有登录。

### 2.3 进度不能掩盖的空白

H-1 ～ H-4 补的是"网关内核"最值钱的部分，但它们都建立在 **单轮请求管线** 上。DSH 的机制不是"更强的网关"，而是"围绕 turn/step 的持久运行时"。这是下一节的核心。

---

## 3. 机制层 gap

### 3.1 总量对比

| 指标 | DSH | Portico |
|---|---|---|
| npm 包 / 插件 | 335 / 约 200 | 8 |
| 生产源码 | 481k 行 TS/TSX（+31k CSS） | 9.9k 行 Python + 4.4k 行 Web |
| 会话事件类型 | **63** 种，`SessionEvent` 有类型表 | **13** 种，payload 自由 JSON |
| 会话格式 | v4，四段迁移链、JSONL/Zstd、崩溃修复 | 无版本化格式；`messages` + `session_events` 双写 |
| 模型可见工具 | **25** 个（文件、Shell、搜索、Web、终端、Office、子 agent、调度、工作流…） | **3** 个（`now` / `echo` / `read_text_file`） |
| 控制面 | Web、headless、ACP、SDK、SDK-minimal | 仅 REST + Web |
| 插件组合 | Cordis 图 + profile/bundle/patch 分层 + HMR | TOML 清单 + pluggy + 固定配置 |
| 客户端 | 70 个包、116 个 slot、typed Remote | 1 个 React 应用、手写 REST/SSE |
| 权限/沙箱 | sandbox policy + FS/Shell 两类 seam + 三级权限 | ScopedFS + 工具审批 |
| 子 agent / 团队 | `subagent` / `agent-team` / `workflow` | 无 |
| 调度 / 后台任务 | `schedule` / `jobs` + UI | 无 |

### 3.2 机制域矩阵（20 域压缩成 14 行）

图例：✅ 可用；🟡 部分；⬜ 基本为空。

| # | 机制域 | DSH 关键实现 | Portico 现状 | 判断 |
|---|---|---|---|---|
| 1 | **会话日志与投影** | 只追加事件日志；`SurfaceOp = append \| replace(startSeq,endSeq)`；`deriveMessages()` 是唯一历史；fork、checkpoint、崩溃修复、v0→v4 迁移 | `session_events` 只追加 + `messages` 表；无 surface op、无投影、无 fork、无版本化格式 | 🟡 形似神不似 |
| 2 | **Agent loop** | `turn/start → step/start → agent/pre-step → agent/request → llm/stream → tool/* → step/end → turn/end`；durable inbox；steering；失败 attempt 留痕；无 turn 预算（可扩展） | 一次请求 + 最多 4 轮工具循环；无 turn/step 状态、无 inbox、无 steering、无 attempt 留痕 | 🟡 只有"循环"，没有"状态机" |
| 3 | **工具运行时** | 29 个工具包 / 25 个模型可见工具；`ToolDefinition` 强制 `output` 与 `presentCall/presentResult`；并发安全标记；`tools/pre-execute` → `execute` → `post-execute` → `result` 五段事件；结果 spill | 注册表 + 手写 JSON Schema 子集 + 3 个内置工具 + 审批挂起；无执行器抽象、无 spill、无并发策略 | 🟡 骨架对了，生态为零 |
| 4 | **权限与沙箱** | 三级权限（read-only / workspace-write / danger-full-access）、`ask` / `never`、会话级 grant、FS/Shell 沙箱后端、权限预设 | `ScopedFS` + 审批；无进程沙箱、无权限预设、无 FS 观察策略 | 🟡 只有"问不问"，没有"能不能" |
| 5 | **上下文工程** | 系统提示词组装、compaction（摘要 + 图片外置 + 工具结果裁剪）、运行时上下文注入（时间/tmux/cwd/todo） | `system_blocks` + 只裁剪不摘要；无运行时上下文注入 | 🟡 压缩方向对，能力少一半 |
| 6 | **模型接入 / 凭证 / 计量** | LLM seam、DeepSeek 适配、retry 插件、request header、token meter、凭证分层 | LiteLLM 多厂商、路由、目录、计量；**没有 retry/failover**，没有 token meter | ✅/🟡 多厂商更强，工程化更弱 |
| 7 | **插件与组合** | Cordis 插件图、profile/bundle/patch 分层、HMR、客户端 `dsh.client` → `__DSH_BOOT__` | TOML 清单 + pluggy + 能力绑定；无图产物、无 profile、无 patch 层、无客户端模块 | 🟡 契约更严，组合能力差一代 |
| 8 | **MCP / 技能** | `mcp-client/manager/resources`；skill provider + filesystem + office | 无 | ⬜ |
| 9 | **子 agent / 团队** | `subagent`（spawn/fork）、`agent-team`、任务板、跨 agent 消息 | 无 | ⬜ |
| 10 | **计划 / 目标 / 待办 / 工作流** | `plan-mode`、`goal`、`todo`、`workflow` + PTC | 无 | ⬜ |
| 11 | **调度 / 后台任务** | `schedule`（RFC 5545 / cron）、`jobs`（后台进程、流式输出） | 无 | ⬜ |
| 12 | **控制面 / API** | Web、headless、ACP、SDK；Typert Remote、会话 follow/page、workspace controller | REST + SSE；无 headless/ACP/SDK；无 typed Remote | ⬜/🟡 |
| 13 | **存储 / 附件 / 工作区 / spill** | storage domain、attachment、workspace、workspace changes、spill、deliverables | SQLite + ScopedFS + 附件（`attachments` 表 + 磁盘字节 + image-offload 预算）；无 spill | 🟡 |
| 14 | **认证 / 安全 / 遥测** | 启动 token、签名 cookie、Host/Origin、权限分级、OTel | 仅 loopback + 写端点同源；无登录、无 trace | ⬜/🟡 |

**覆盖判断**：按机制域数，Portico **0/14 达到 DSH 等价完整、8/14 部分、6/14 为空**（模型接入是唯一接近完整的一项，但还缺 retry/token meter）；按"支撑一个 DSH 等价 UI 所需的 Host 能力"算，不足 **1/5**。

### 3.3 五个结构性差异（比功能清单更重要）

#### 3.3.1 会话是"事件表"还是"事件源"

DSH 的会话日志是**唯一事实来源**：模型看到的每一个输入都是日志里的事件，消息历史是投影；压缩用 `surfaceOp: replace` 遮蔽旧节点而不是删除；fork 是前缀拷贝；崩溃修复会补 `turn/end` 和缺失的 `tool/result`；格式有 v0→v4 的迁移链。

Portico 是**两张表并存**：`messages` 存"给模型看的历史"，`session_events` 存"发生过的事"。这带来三个直接后果：

- 事件流只能"看"，不能"重放成会话"——刷新后 UI 仍从 `messages` 渲染；
- fork、编辑重发、分支、会话搜索都没有地基；
- 压缩只裁当前请求，历史里仍是完整消息，模型与用户看到的历史不一致。

**这一条是 UI 一致性的第一块地基**：DSH 的 Chat/Trajectory 都从同一个事件窗口投影出来，没有它，Trajectory 和 Turn 导航无法做到"与 Chat 同源"。

#### 3.3.2 Agent loop 是"一轮请求"还是"持久 turn"

DSH 的 turn 可以跨多次 HTTP 请求、跨工具审批、跨断线重连存活；输入进入 durable inbox，steering 在 turn 中间插入；每个 step 有独立的 request header 和 attempt 记录；失败 attempt 也留日志。

Portico 的 turn 是**一次 SSE 响应的生命周期**：审批挂起时主动结束流，用户批准后客户端再发一次 `tool_resume` 请求续跑。这个设计在"网关"语境下是聪明的（不占连接、重启不丢），但它没有"turn"这个一等对象，因此：

- 无法在 turn 中间插入 steering / queue；
- 无法在 UI 上表达"第 N 轮第 M 步"；
- 无法做 goal / plan / todo 的轮次驱动；
- 无法让子 agent 共享同一棵树。

#### 3.3.3 工具是"函数"还是"带展示协议的能力"

DSH 的每个工具不仅有 JSON Schema，还有 `presentCall` / `presentResult`：同一个工具调用在 Chat 里渲染成什么卡片、在 Trajectory 里显示什么字段，由工具自己声明。客户端有 **59 个 keyed tool view**（read/bash/search/office/present/ask…），通用的卡片只是兜底。

Portico 的工具只有 `name/description/parameters/requires_approval`，前端用一张通用卡片显示 JSON 参数和输出。要做"UI 一致"，必须先把工具的展示协议补上——否则 59 种卡片无从谈起。

#### 3.3.4 插件是"配置图"还是"清单"

DSH 的启动是：空根 + 有序 bundle patch + profile patch + home patch + CLI overlay；每条 patch 按 id 替换/插入，缺失/冲突/非法组合在启动时失败；客户端插件由 `dsh.client` 声明，Host 组合 `__DSH_BOOT__`，浏览器懒加载。

Portico 是：扫描 `plugins/*/plugin.toml`，校验清单，按 `depends/requires` 拓扑排序，启动。**清单契约比 DSH 严**（这是优点），但没有 profile 分层、没有 patch 覆盖、没有客户端插件、没有 HMR 图。对 UI 的直接后果：DSH 的每个设置页/侧栏/面板都是插件贡献的，Portico 的 UI 是单体，加一个界面就要改主应用。

#### 3.3.5 通信是"REST"还是"typed Remote + 投影"

DSH 的 Host 用 Typert decorator 暴露方法，生成严格 descriptor；客户端 `ctx.remote.<namespace>` 拿到类型化方法；会话是 `follow` 流 + `page` 分页；workspace、jobs、terminal 各有自己的 baseline/increment 恢复语义；鉴权是启动 token 换签名 cookie。

Portico 是 30 条 REST + 一条 SSE。功能上够用，但没有：

- 统一的会话 follow / 历史分页 / 断线基线替换；
- workspace / terminal / files 的流式增量；
- 客户端 model 层（identity 稳定、竞态合并）；
- typed 生成（前端类型靠手写 `types.ts`，390 行）。

### 3.4 机制层结论：哪些必须补，哪些可以缓

**为支撑"UI 完全一致"必须补的 Host 能力**（按 UI 表面倒推）：

1. 会话投影 + follow/page（Chat、Trajectory、Turn 导航、统计）；
2. workspace / files / 文件预览 / terminal（右栏 9 类 tab）；
3. settings schema 服务（5 个设置分区、13 条 General 行、4 个插件配置页）；
4. approvals / user questions / plan review（composer takeover）；
5. jobs / schedule（任务页、后台任务面板）；
6. subagent / team / workflow（子 agent 面板、任务板、工作流节点）；
7. plugin inventory / manager / market（插件页、Discover）；
8. message feedback、account、通知、onboarding（T2 表面）。

**为"agent 本身可用"必须补的**：agent loop、工具生态（文件/Shell/搜索/Web/终端/Office）、sandbox、MCP、skills、subagent/workflow/goal。

**可以缓的**：ACP / SDK / 桌面壳、computer use、LSP、forge/liveshare/语音等 experimental。它们不影响"shipped Web 的日常表面"。

**必须保留的 Portico 优势**：多厂商 LiteLLM 适配（DSH 只有 DeepSeek + pi-ai 两家）、模型目录动态发现、严格清单契约、配置写入器的校验/备份/原子性。这些是"网关"的真正价值，不应该在转向 harness 时丢掉。

---

## 4. UI 层 gap（"完全一致"）

### 4.1 先把"完全一致"定义清楚

"像素一致"只是第一层。要做到用户感知的完全一致，至少五层同时成立：

1. **像素**：颜色、字体、字号、行高、圆角、阴影、间距、图标、滚动条、动效曲线；
2. **行为**：快捷键、hover/focus、菜单、拖拽、折叠、滚动跟随、分页、断线恢复；
3. **状态**：同一份会话数据在 Chat 与 Trajectory 同源；刷新后滚动位置、折叠状态、草稿、右侧栏布局的恢复规则；
4. **平台**：macOS 窗口 chrome、Windows 标题栏、<768 抽屉、<1024 自动收起、触摸/键盘；
5. **内容**：8 种语言、约 2,700 个 key、空状态/错误/加载/权限受限文案。

任何一层缺失，用户都会觉得"不是那个东西"。Portico 目前五层都不成立。

### 4.2 量化差异

| 维度 | DSH | Portico | 倍率/覆盖 |
|---|---|---|---|
| 客户端包 | 70（62 个 UI 包 + 8 个基础设施） | 1 个应用 | — |
| UI 源码 | 193,601 行（0.2.2 口径；master 221,902） | 4,365 行 | **约 51×（master）** |
| 可见表面 | 约 34 个（3 主面板 + 9 右栏 + 5 设置分区 + 10+ 浮层） | 3 个视图 + 审批卡片 | **约 10%** |
| slot 类型 | 116 个声明 | 0 | **0** |
| 主面板 | 3（conversation / plugins / schedules） | 1（对话） | 1/3 |
| 右栏 tab | 9 类（files / preview / browser / terminal / schedule / plan / subagent / changes / guide） | 0 | 0 |
| 设置分区 | 5（Account / General / Models / Agent presets / Plugins） | 1 个长页（厂商/别名/密钥） | 约 1/5 |
| General 设置行 | 13 条 | 0 | 0 |
| 主题 token | 236 个分层 token + 180 条字体声明 | 11 个颜色变量 + 17 处硬编码 | 约 0% |
| 语言 | 8 种、56 个命名空间、约 2,700 key | 1 种（硬编码） | 0 |
| 图标 | 113 个 `Icon*` + FileTypeIcon 家族 | 84 行内联 SVG | — |
| 快捷键 | 命令注册表 + 480×600 速查/录制 | Enter / Shift+Enter | 约 0% |
| 深色模式 | light / dark / system + 字体族/字号 | 仅 light | 0 |
| 响应式断点 | 768 / 1024 + 移动抽屉 + 桌面壳 | 固定 288px，窄屏溢出 | 0 |

### 4.3 设计基座差异（为什么"换个皮"不行）

| 维度 | DSH | Portico | 结论 |
|---|---|---|---|
| 主色 | 中性黑主按钮；品牌蓝 `deepseek-500 rgb(65,118,230)`；完整 blue/green/red/amber/violet 色阶 | 蓝色主按钮 `#3366ff`；Tailwind slate 中性色 | 视觉语言不同 |
| 背景 | 白底 + 侧栏玻璃/蓝紫洗色；深色 `rgb(21,21,23)` | 浅灰 `#f7f8fa` | 不同 |
| 字体 | `-apple-system`/SF 栈；品牌 Montserrat 300/400/500；内容 14px、代码 11px、终端 13px，可调 | 系统栈，固定 14px | 不同 |
| 圆角 | 4/8/12/16/20/28px + `superellipse(1.5)` | Tailwind 6/8/12/16px | 不同 |
| 阴影 | lv1–lv3 + elevation trio + 0.5px hairline | 基本无阴影 | 不同 |
| 布局 | 侧栏 280（264–420，rail 56）、右栏 ≥300、中心 ≥400、右栏首开 45%、上限 70% | 侧栏 288，无右栏 | 不同 |
| 动效 | 0.1/0.2/0.3s `cubic-bezier(.4,0,.2,1)`，fold/rail/drawer 各自有 reduced-motion | 仅全局 reduced-motion | 不同 |
| 滚动条 | 5px、胶囊、l1/l2 两档、Firefox/WebKit 双路径 | 浏览器默认 | 不同 |
| 图标 | 113 个 sprite symbol，可被主题替换 | 内联 SVG | 不同 |
| 国际化 | 8 语言、`Intl` 相对时间/复数/键帽 | 硬编码中文 | 不同 |
| 可访问性 | 953 处 `aria-*`、焦点陷阱/恢复、`aria-keyshortcuts`、forced-colors | 部分 aria、无焦点管理 | 差距大 |
| 桌面壳 | macOS 48px 顶部净空、Windows caption、拖拽区、满屏右栏 | 无 | 0 |

### 4.4 屏幕级矩阵

把 DSH 的表面按"做 UI 一致必须先有什么"分三档。状态：✅ 已有 / 🟡 部分 / ⬜ 无。

**T0：壳 + 对话 + 设置（不做完就谈不上"像"）**

| # | 表面 | DSH 内容 | Portico | 阻塞的 Host 能力 |
|---|---|---|---|---|
| 1 | AppFrame 三栏 + 拖拽 + 响应式 | 侧栏/中心/右栏、rail、抽屉、mac/win chrome | ⬜ | 无（纯前端） |
| 2 | 左栏壳（品牌/新建/面板/设置/账户） | 品牌行、New Session、全局面板行、底部设置 | 🟡 只有会话列表 + 新建 | session/workspace RPC |
| 3 | 会话/工作区树 | 分组/平铺、搜索、置顶、重排、fork、归档、重命名、右键菜单 | 🟡 只有列表/删除 | session fork/archive/search、workspace |
| 4 | 会话头 + View tabs | 标题/面包屑/操作带/Chat+Trajectory/More | 🟡 顶栏 + 两个自造 tab | turn outline、view registry |
| 5 | Chat 转录 | Turn/Step 分组、过程折叠、4 种展示模式、推理、工具树、统计、消息操作 | 🟡 消息/推理/工具卡/用量 | 事件投影、tool presentation |
| 6 | Composer | Lexical、`/` `@`、附件、模型/权限、队列/steering、上下文环、goal/todo dock | 🟡 纯文本 textarea + 附件 | commands |
| 7 | 设置壳 + General + Models | 800×800、5 分区、13 行 General、模型卡/密钥 | 🟡 一个长页，厂商/别名/密钥 | settings schema、credentials |
| 8 | 主题 / i18n / 快捷键 / a11y | light/dark/system、8 语言、命令注册表、焦点管理 | ⬜/🟡 | 无（纯前端，但工作量巨大） |
| 9 | 右栏 | files/preview/browser/terminal/schedule/plan/subagent/changes | ⬜ | workspaceFiles、terminal、browser |

**T1：日常 agent 表面（"能用"与"像 DSH"的分水岭）**

| # | 表面 | Portico |
|---|---|---|
| 10 | Trajectory（虚拟化事件账本 + 计时总览 + 记录检查器） | ⬜（现有"事件流"是调试视图，不是 Trajectory） |
| 11 | 59 个 keyed tool view | 🟡 1 张通用卡 |
| 12 | 审批 takeover / ask_user / plan review | 🟡 审批卡片（非 takeover） |
| 13 | Goal / Todo / Queue dock | ⬜ |
| 14 | Jobs 面板 | ⬜ |
| 15 | Schedule 任务页 | ⬜ |
| 16 | Subagent 目录 / Team 任务板 / Workflow 节点 | ⬜ |
| 17 | Files / Preview / Terminal / Browser | ⬜ |
| 18 | Deliverables / Changes review | ⬜ |
| 19 | Plugin manager / Discover / Inventory | ⬜ |
| 20 | Message feedback / 灯箱 / 右键菜单 | ⬜ |

**T2：完整 shipped 表面（"完全一致"的最后 20%）**

| # | 表面 | Portico |
|---|---|---|
| 21 | Account / billing / notifications / onboarding | ⬜ |
| 22 | Agent presets 编辑器 | ⬜ |
| 23 | 快捷键速查/录制 | ⬜ |
| 24 | Plugin market / 官方插件页 | ⬜ |
| 25 | 移动抽屉 / 触摸 | ⬜ |
| 26 | macOS / Windows 窗口 chrome | ⬜ |
| 27 | Service version / 重连 / 降级对话框 | ⬜ |
| 28 | 语音 / Computer Use / Forge / LiveShare 等 experimental | ⬜ |

**结论**：T0 9 项里 0 项完成、6 项部分（其中 3 项只是雏形）；T1 11 项里 0 项完成、2 项部分；T2 8 项全空。**按表面算约 10%，按代码量算约 2.3%。**

### 4.5 客户端架构差异（"像"和"是"的区别）

DSH 的 Web 客户端分四层：

```
Host 状态（service + controller）
  → Typert Remote / follow/page 传输
    → Client model（identity 稳定、竞态合并）
      → UI adapter（SessionProvider、useProjection）
        → Conversation 组装（event/view/group registry）
          → Slots（116 个声明）→ React
```

Portico 是：

```
TanStack Query（REST）
  → Zustand（草稿/侧栏/选中会话）
    → useReducer（单次流）
      → 单体 React 组件树
```

差异不在"用了什么库"，而在**扩展模型**：

- DSH 的每个界面都是 slot 的 occupant；加一个设置行、一个右栏 tab、一个工具卡，不需要改主应用。
- Portico 加一个界面要改 `ChatPage`/`SettingsPage`，主应用会越来越胖。
- DSH 的 Chat 与 Trajectory 共享事件窗口但各自投影；Portico 的"事件流"与"对话"是两套数据源（`session_events` vs `messages`），天然对不上。
- DSH 的 UI 可以跟着 Host 插件热更新/HMR；Portico 的 UI 是静态构建。

**要"完全一致"，必须连这套客户端运行时一起复刻，或者直接复用。** 只复刻组件而不复刻运行时，得到的是"长得像、一改就散"的仿制品。

### 4.6 一个具体例子：同一条工具调用

| | DSH | Portico |
|---|---|---|
| 事件 | `tool/call`（原始 JSON 字符串）+ `tool/result`（含 `isError`、`meta`、展示数据） | `function_call` / `function_call_output` 两条消息行 |
| 历史 | 从会话日志投影，Chat 与 Trajectory 各自解释 | 从 `messages` 表读，事件流里另有一份 |
| 展示 | 59 种 keyed view；工具自己声明 `presentCall/presentResult` | 1 张通用卡片：名称、状态、JSON 参数、输出 |
| 审批 | composer takeover（Enter 允许 / Esc 拒绝 / Always allow） | 卡片内三个按钮 + 二次请求续跑 |
| 断线 | turn 状态在 Host，重连后 follow 续上 | 审批挂起即结束流，靠 `tool_resume` 重发 |

这不是"卡片样式"的差距，是**数据模型 + 展示协议 + turn 生命周期**三件事的差距。

---

## 5. 路线与工作量

### 5.1 四条路线

| 路线 | 做法 | UI 一致度 | 到 T0 | 到 T2 | 主要工作 | 风险 |
|---|---|---|---|---|---|---|
| **A 自研复刻** | 保留 Portico 内核，按 DSH 源码重写 70–81 个客户端包 + Host 能力 | 可达但需持续追平 | 3–4 个月 | 9–14 个月 | 复刻 UI/运行时 + 补 Host 机制 | **高**：永久追上游 |
| **B 复用客户端** | 直接使用 DSH 的 `dsh-client-*` 包；Portico 实现 DSH Host 协议（Remote、session、workspace、settings、files、terminal…） | 高（上游更新可直接拉） | 3–4 个月 | 6–9 个月 | 协议适配 + Host 服务 + 品牌替换 | 中高：绑定 DSH 协议版本 |
| **C DSH 作宿主** | DSH 原样运行；Portico 作为模型提供方（OpenAI 兼容端点或 LLM adapter 插件） | **100%** | 2–4 周 | 1–2 个月 | 写 provider 适配 + 设置页 | 低；但 Portico 不再是 harness |
| **D 混合** | DSH 做 UI/agent 宿主；Portico 保留独立网关（多厂商/目录/计量），DSH 通过 provider 调用它 | **100%** | 2–4 周 | 2–3 个月 | provider 协议 + 计量/鉴权 + 部署 | 低；两套运行时 |

> 估算口径：单人、含测试与像素验收、AI 辅助；传统工程估算约为表中的 1.8–2.5 倍。A 的 T2 是"当前 rc 的完整表面"，不含 experimental。

### 5.2 推荐

**如果"UI 完全一致"不可协商，推荐 D，其次 C。**

理由：

1. **D 用 2–4 周拿到 100% 的 UI 与 agent 体验**，同时保留 Portico 真正的差异化——开箱的多厂商目录、优先级路由、按厂商计费、配置写入器。DSH 本身能通过 `llm-pi-ai` 或手写 provider 接多家模型，但那是"每个部署自己配"；Portico 已经把 MiniMax / 智谱 / OpenAI 兼容端点的发现、别名、路由和计量做成了产品。把 Portico 作为 DSH 的 provider，正好补上 DSH 在"网关"这一层的空白。
2. **B 是"要保留自有 harness"时的理性上限**：复用客户端能拿到高保真 UI，但 Host 协议、会话格式（v4）、116 个 slot、settings schema 都要对齐；本质上是在 Portico 里重建 DSH 的 Host，工作量并不小。
3. **A 不推荐**：为"完全一致"重写 19 万行客户端 + 30 万行 Host，还要每月追 rc，投入产出比最差。除非 Portico 的内核本身就是产品（例如要卖给不能装 DSH 的场景），否则没有理由。

**一个需要你拍板的矛盾**：项目现在的定位是"自研 agent harness"，但"UI 完全一致"指向的是"成为 DSH"。这两件事不能同时成立——要么产品是 DSH 的替代前端（B/A），要么产品是 DSH 的模型/能力后端（C/D）。建议先选定位，再排期。

### 5.3 如果选 B，最小落地顺序

1. **协议骨架（2–3 周）**：fork 需要的 `dsh-client-*` 包；实现 `__DSH_BOOT__` + `/plugins` + 启动 token/cookie；先让 AppFrame + 空 Chat 渲染出来。
2. **会话 Host（4–6 周）**：session follow/page、事件窗口、projection、Chat/Trajectory 双视图；对齐 63 种事件里的前 20 种。
3. **T0 设置与输入（4–5 周）**：settings schema/表单、模型页、composer（附件/`@`/`/`/权限/队列）。
4. **T1 右栏与任务（6–8 周）**：workspaceFiles、preview、terminal、schedule、jobs、subagent、plugin inventory。
5. **像素/国际化/桌面（4–6 周）**：8 语言、主题、快捷键、mac/win chrome、视觉回归。

### 5.4 如果选 D，最小落地顺序

1. **Portico 暴露 OpenAI 兼容端点**（已有 LiteLLM，补 `/v1/chat/completions` 与模型列表即可）；
2. **DSH 侧声明 provider**（`llm-pi-ai` 或自定义 adapter），把 base URL 指向 Portico；
3. **鉴权与计量**：Portico 侧发 key，DSH 侧配置 credential；
4. **验证**：用 DSH Web 跑一次真实对话，确认流式、工具、计费都通；
5. **决定是否保留 Portico 自己的 Web UI**（建议保留为管理台，不再追求与 DSH 一致）。

---

## 6. 风险与陷阱

1. **上游漂移**：DSH 是上万次提交、高频 rc 的活跃仓库；A/B 两条路线都要持续 rebase/适配，"完全一致"是移动靶。选 C/D 则天然跟随。
2. **协议耦合**：B 需要对齐会话格式 v4、63 种事件、Typert descriptor、116 个 slot 的 props 形状；任何一处不一致都会在运行时炸，且错误信息往往在浏览器深处。
3. **像素级差异**：0.5px hairline、`superellipse(1.5)`、5px 滚动条、Montserrat、mac/win chrome、系统字体渲染；同一套 CSS 在不同平台仍会有肉眼差异，需要视觉回归基线。
4. **国际化**：约 2,700 个 key × 8 语言；中文文案的断行/标点/复数规则会在像素级暴露。
5. **品牌与许可**：DSH 代码是 MIT，但 DeepSeek 名称、鲸鱼图形、Montserrat 之外的品牌资产不随代码授权；"完全一致"若包含品牌，需要另行确认。复用客户端时建议替换品牌层（`ui-brand-official`、`ui-theme` 的 icon replacements）。
6. **安全基线**：Portico 目前无登录、无 CSRF、无进程沙箱；DSH 有启动 token、签名 cookie、三级权限、sandbox。转向 UI 一致时，安全不能只做表面。
7. **测试与验收**：DSH 的 UI 有大量组件/交互测试；Portico 目前 399 个后端测试、75 个前端用例、无 Playwright、无视觉回归。UI 一致需要新的验收体系（截图对比 + 关键路径 E2E + 键盘/读屏走查）。
8. **"看起来一样"不等于"行为一样"**：折叠时机、滚动跟随、队列 vs steering、审批 takeover、断线恢复、右侧栏 per-session 布局，这些行为差异比颜色更伤体验。

---

## 7. 下一步建议

**先做决策，再写代码。** 建议本周内回答三个问题：

1. Portico 的最终产品是"自有 harness"还是"DSH 的模型/能力后端"？
2. "UI 完全一致"是硬指标，还是"接近 DSH 的体验"即可？
3. 能否接受把 DSH 作为上游依赖（B/C/D），还是必须 100% 自有代码（A）？

对应的下一步：

- **选 D**：我可以在 1–2 天内给出 Portico OpenAI 兼容端点的适配方案与 DSH provider 配置，并跑通一次真实对话。
- **选 B**：先做 2 周 spike——用 DSH 客户端包渲染 AppFrame + Chat 空壳，验证启动注入、鉴权、session follow 三件事；通过后再排 6–9 个月的计划。
- **选 A**：需要接受"先补 Host 机制（3–4 个月）再谈 UI"，并把"完全一致"改为"分表面、分阶段对齐"。

如果选自研，最小可用集已经单独拆好：[`docs/mvp-scope.md`](mvp-scope.md)（6–7 周，先做 3.5–4 周的代码 agent 闭环）。

---

## 附录 A：数据来源与计数口径

- DSH 包与源码：桌面端 `app.asar` 内的 `dsh/node_modules/@deepseek-ai/*`（0.2.2-rc.5），336 个目录 / 335 个有 `package.json`；LOC 为 `src/**/*.{ts,tsx,js}`（机制）与 `src/**/*.{ts,tsx,css}`（UI）的物理行数。
- DSH 文档：同目录 `@deepseek-ai/dsh/docs`（484 个 md，含 `architecture.zh.md`、`subsystems/*.zh.md`、`tool-catalog.md`、`config-catalog.md`）。
- Portico：`git ls-files` + `wc -l`；测试数来自 `pytest` 实际运行（399 passed）、`tsc --noEmit`、`ruff`、`portico plugin check`。
- "可见表面"按 DSH 客户端包的 `main` / `settings.section` / `sidebarRightTabs` / `conversation.view` / `plugins.tab` 注册与 README 枚举；不同统计口径会在 34–44 之间浮动，本文取保守的 34。
- 工作量估算为单人、含测试与验收的区间，不是承诺；AI 辅助可压缩编码时间，但不压缩协议适配与像素验收。

## 附录 B：DSH 的 20 个机制域（包数 / LOC）

| 域 | 包数 | LOC | 代表包 |
|---|---:|---:|---|
| session | 26 | 29,219 | `dsh-session`、`session-persistence-jsonl`、`session-format-v*` |
| client/UI | 70 | 162,928 TS + 30,673 CSS | `ui-conversation`、`ui-chat`、`ui-trajectory` |
| plugin/boot | 23 | 47,552 | `cordis`、`app-boot`、`plugin-manager`、`hmr` |
| tools | 31 | 26,724 | `dsh-tools`、`tool-fs`、`tool-bash`、`tool-web` |
| execution | 17 | 14,895 | `fs`、`shell`、`subprocess`、`terminal` |
| permissions | 10 | 7,417 | `sandbox`、`sandbox-policy`、`user-approval` |
| llm | 13 | 18,764 | `llm`、`llm-deepseek`、`llm-pi-ai`、`token-meter` |
| compaction/context | 14 | 8,567 | `compaction-basic`、`tool-result-pruner`、`image-offload` |
| storage/spill | 11 | 8,365 | `storage-domain`、`spill`、`attachment`、`workspace` |
| host/web | 13 | 7,881 | `host-webserver`、`web-search-deepseek`、`http-proxy` |
| api controllers | 9 | 24,542 | `api-session-controller`、`api-gateway`、`api-workspace-files` |
| subagent/team | 4 | 6,207 | `subagent`、`agent-team` |
| plan/goal/todo/workflow | 6 | 4,273 | `plan-mode`、`goal`、`workflow` |
| schedule/jobs | 3 | 5,340 | `schedule`、`jobs` |
| control planes | 12 | 6,076 | `dsh`、`headless`、`acp`、`sdk` |
| skills/MCP | 6 | 4,933 | `skill`、`mcp-client`、`mcp-resources` |
| agent kernel | 10 | 6,707 | `agent`、`agent-loop`、`scope`、`system-prompt` |
| telemetry/identity | 5 | 1,382 | `otel`、`message-feedback` |
| utils | 14 | 4,319 | `util-time`、`atomic-write`、`output-retention` |
| experimental | 38 | 85,389 | `liveshare`、`forge`、`inspector`、`voice-input` |

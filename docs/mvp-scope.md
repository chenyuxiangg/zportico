# Portico 最小可用集（MVP）梳理

> 前提：**自研**，保留现有微内核与插件总线，不采用 DSH 的客户端/宿主。
> 目标：做一个**自己每天能用的个人代码 agent**——选工作区、让模型读/搜/改/跑、危险操作先审批、刷新后能继续。
> 明确不追求：DSH 的像素级 UI、116 个 slot、70 个客户端包、多 agent/调度/MCP/技能市场。
> 基线：`main` @ `1f7ad15`，8 个插件、399 个 pytest、现有管线已支持工具循环与审批挂起。

## 0. 一句话

**MVP = 1 套会话/工作区模型 + 6 个代码工具 + 1 个审批门 + 3 个界面（会话、对话、文件）。**

按 6–7 周排：前 3.5–4 周做到“能在真实仓库里改一个文件并跑通测试”，后 3 周补文件面板、diff、分组和验收。做完再决定要不要往 DSH 那种完整 harness 走。

---

## 1. 验收剧本（MVP 的唯一标准）

在一个真实的小仓库里，用户能完成下面这条链，中间不碰命令行、不改配置文件：

1. 打开 Web，选择一个工作区（例如 `~/code/demo`）和一个模型；
2. 输入：“找到 `calc.py` 里 `divide` 的除零 bug，修掉并跑测试”；
3. Agent 依次：`glob`/`grep` 找文件 → `read` 读代码 → `edit` 提交修改（弹出审批，显示 old/new）→ `bash` 跑 `pytest`（弹出审批，显示命令）；
4. 用户批准后，界面显示 diff、命令输出、测试结果；
5. 刷新页面：会话、消息、工具卡片、待审批状态都还在，可以继续追问；
6. 点“停止”：上游请求取消，已产生的 token 照常计量；
7. 工作区外的路径读写、未批准的命令一律不执行。

**Done 的定义**：上面 7 条全过 + `pytest` 全绿 + 一条 Playwright 冒烟 + 一份 5 分钟演示脚本。

---

## 2. 范围

### 2.1 做（IN）

| 模块 | 最小内容 |
|---|---|
| 会话 | 每会话一个工作区；会话列表/新建/删除/重命名；消息与工具结果持久化；刷新可恢复 |
| 模型 | 沿用现有别名/路由/请求级覆盖；模型选择器；密钥走现有设置页 |
| 工具 | `read` / `write` / `edit` / `bash` / `glob` / `grep` 六个 |
| 审批 | 写文件与执行命令必须审批；支持“允许一次 / 本会话始终允许 / 拒绝”；拒绝要回填给模型 |
| 上下文 | 系统提示词组装（工作区、工具规则、`AGENTS.md`/`CLAUDE.md`）；沿用现有压缩 |
| 对话 UI | 消息流、推理折叠、工具卡片、diff、命令输出、审批条、停止/重试、用量 |
| 文件 UI | 工作区文件树、文本预览、语法高亮、diff 展示 |
| 安全 | 工作区路径围栏；命令 cwd 固定在工作区；输出/超时上限；敏感文件默认不读 |
| 质量 | 单测 + 假模型 E2E + Playwright 冒烟 + `plugin check` |

### 2.2 不做（OUT，至少 MVP 不做）

- DSH 的 UI 一致：不做 116 个 slot、右栏 9 类 tab、8 语言、深浅色、mac/win 窗口壳；
- 子 agent / 团队 / 工作流 / 目标 / 计划 / 待办 / 调度 / 后台任务；
- MCP、技能包、Office、浏览器、终端面板、Computer Use；
- 插件市场 / 插件管理 UI / 账号 / 多用户 / 登录（本机单人，仅 loopback）；
- 会话 fork/分支、消息编辑重发、附件/图片、语音；
- 完整事件溯源（保留现有 `messages` + `session_events` 双写，只加 `turn_id`）；
- ACP / SDK / headless / 桌面壳 / Windows 适配。

> 这些不是“永远不做”，是 MVP 之后按使用频率再排；先保证每天愿意打开它。

---

## 3. 技术方案

### 3.1 复用与改造（不重写）

**直接复用**：

- `kernel/plugins.py` 的清单校验、能力绑定、拓扑加载；
- `kernel/pipeline.py` 的 `_run_rounds` 工具循环、压缩、溢出恢复、取消；
- `tool_runtime` 的注册表、参数校验、审批表、`tool_resume` 续跑；
- `api.v1` 的会话/消息/事件/SSE/设置端点；
- `context.compaction`、`meter.sqlite`、`stream.sse`；
- Web 的 SSE 解析、`streamReducer`、Markdown、设置页骨架。

**需要改**：

| 改动 | 位置 | 原因 |
|---|---|---|
| 会话增加 `workspace` | `sessions` 表 + `SessionStore` + `POST /sessions` | 工具与文件面板需要根目录 |
| 消息增加 `turn_id` | `messages` 表 + `add_item` + API | UI 按轮分组、刷新后仍能分组 |
| 工具执行传入工作区 | `ToolRuntime.execute(..., context=...)` + `pipeline._tool_phase` | 工具要按会话解析路径，而不是插件的静态 `ctx.fs` |
| 工具结果带展示元数据 | `ToolOutcome.meta` + `tool_result_item` + 持久化 | diff/路径/行数给 UI，不靠解析文本 |
| 新插件 `tools.code` | `plugins/tools_code/` | 代码工具独立于通用 `tool_runtime` |
| 权限允许 `process:spawn` | `kernel/plugins.py` 的权限正则 | 声明命令执行能力（MVP 仅声明，不是 OS 沙箱） |
| 系统提示词 | `kernel/prompt.py` + `api.v1` 组装 | 没有提示词，工具调用质量不可用 |
| UI 三栏与工具卡 | `web/src/features/*` | 现有界面只有通用卡片 |

### 3.2 会话与工作区

- `sessions.workspace TEXT`（迁移 `003_session_workspace.sql`），默认取 `agent.default_workspace`；
- 配置新增：

```yaml
agent:
  allowed_roots: ["~/code", "~/work"]
  default_workspace: "~/code"
  max_rounds: 0           # 0 = 不限制（DSH 风格）；正数为可选硬上限
  command_timeout_s: 120
  max_output_chars: 20000
```

- `GET /api/v1/workspaces`：列出 `allowed_roots` 及其一级子目录（只读，不做文件管理器）；
- `POST /api/v1/sessions` 接受 `workspace`；服务端校验它位于 `allowed_roots` 内，规范化后落库；
- 工具与文件接口**只从会话记录取 workspace**，不接受客户端在聊天请求里传路径（防止模型/前端越权）；
- 路径围栏统一用一个 `WorkspaceFS` 小类：`resolve()` 后必须满足 `target == root or root in target.parents`，并拒绝 `.git/`、`node_modules/`、`.env*`、`*.pem`、`id_rsa*` 等默认模式。

### 3.3 六个工具

新插件 `tools.code` 提供 `tool_provider` 能力；`tool_runtime` 不变，只负责“判定 → 校验 → 执行 → 回填”。

| 工具 | 参数 | 审批 | 返回（给模型） | 展示元数据（给 UI） |
|---|---|---|---|---|
| `read` | `path`, `offset?`, `limit?` | 否 | 带行号的文本；文件 ≤1 MiB、≤10k 行，结果 ≤32 KiB | `path`, `lines`, `truncated` |
| `glob` | `pattern`, `path?` | 否 | 匹配文件列表（最多 500） | `matches[]` |
| `grep` | `pattern`, `path?`, `include?` | 否 | `path:line: text`（最多 200） | `matches[]` |
| `write` | `path`, `content` | **是** | 写入字节数 + diff 摘要 | `path`, `diff`, `added/removed` |
| `edit` | `path`, `old_string`, `new_string`, `replace_all?` | **是** | 替换次数 + diff 摘要；`old_string` 必须唯一 | `path`, `diff`, `added/removed` |
| `bash` | `command`, `timeout_s?` | **是** | `exit_code` + stdout/stderr（各 16 KiB head+tail） | `command`, `cwd`, `exit_code`, `duration_ms` |

实现要点：

- `read`/`edit`/`write` 走 `WorkspaceFS`，不经过插件的静态 `ctx.fs`（后者是插件级授权，无法按会话切换）；
- `bash` 用 `asyncio.create_subprocess_shell`，`cwd=workspace`，`env` 只保留 `PATH/HOME/LANG/LC_*/TERM` 与用户显式配置，超时 `kill()` 整个进程组；
- `edit` 用唯一子串匹配；0 次或多次匹配都返回结构化错误，让模型重试；
- `write`/`edit` 计算 unified diff（Python `difflib`），放进 `ToolOutcome.meta.diff`；
- 具体上限建议直接沿用 zgraph `builtin/constants.rs` 的成熟值（read 1 MiB/10k 行、write 1 MiB、结果 32 KiB、bash 命令 8 KiB/最大 600s）；规则与测试见 [`zgraph-assessment.md`](zgraph-assessment.md)；
- 所有输出走现有 `render_output` 截断；二进制/超大文件直接拒绝；
- `bash` 的输出在命令结束后一次性返回（MVP 不做流式输出）；超时或被取消时必须 kill 整个进程组，不能留孤儿进程；
- 六个工具的 `requires_approval` 由插件声明，`approval_mode=per_tool` 沿用。

**为什么单独一个插件**：`tool.runtime` 是通用运行时（注册、审批、回填），`tools.code` 是“代码 agent 的工具集”。以后加 MCP/技能/子 agent，不应该继续往运行时里塞。

### 3.4 审批与安全

审批沿用现有语义，但 UI 与预览要补齐：

```
模型返回 tool_calls
  → tool_runtime.decide：read/glob/grep 直接 execute
  → write/edit/bash：写 pending + 发 tool.approval_required（SSE 结束后流）
  → 用户点“允许/始终/拒绝”
  → POST /tool-approvals/{call_id}，再发 tool_resume 续跑
```

- **预览**：审批条展示 `write/edit` 的 path + old/new（或简化 diff）+ `bash` 的 command；不要求审批前算完整 diff（执行后结果里给完整 diff）。
- **始终允许**：现有 `tool_grants` 按 `(session_id, tool_name)` 生效；`bash` 的“始终允许”风险高，UI 要二次确认文案。
- **安全边界**：审批不是沙箱。MVP 的保证只有：cwd 在工作区、路径围栏、环境变量收敛、超时/输出上限、未批准不执行。真正的进程沙箱归 P1；如果 MVP 有余量，可按 zgraph 的 Seatbelt profile 给 `bash` 加 macOS 沙箱（见 [`zgraph-assessment.md`](zgraph-assessment.md)）。
- **敏感文件**：`read/grep/glob` 默认跳过 `.env*`、`*.pem`、`id_rsa*`、`.git/`、`node_modules/`；用户可以显式放开（P1）。

### 3.5 系统提示词

新增 `kernel/prompt.py`（纯函数，便于测试）：

```python
def build_system_blocks(*, workspace, tools, instructions, os_name, now) -> list[SystemBlock]:
    ...
```

内容最小集：

1. 角色：Portico 代码 agent；
2. 工作区绝对路径、OS、日期；
3. 工具使用规则：先读后改、优先 `edit`、改完跑测试、危险命令先说明；
4. 指令文件：工作区根目录 `AGENTS.md` / `CLAUDE.md`（取第一个，最多 8KB）；
5. 工具列表由现有 `CanonicalRequest.tools` 携带，不重复塞进提示词。

`api.v1` 在构造 `CanonicalRequest` 时，如果请求没有 `system_blocks`，注入这些块；用户/客户端显式给了就不覆盖。

### 3.6 UI 最小界面

**布局**（桌面优先，不做移动抽屉）：

```
┌─────────────────────────────────────────────────────────────┐
│ workspace ▾   model ▾    [对话] [文件] [设置]     ● 运行中  │
├──────────┬───────────────────────────────┬──────────────────┤
│ 会话      │  turn 1                       │ 文件树            │
│ + 新建    │   user: ...                   │ ▾ src/           │
│ ───────  │   assistant: ...              │   calc.py        │
│ demo 1   │   [read src/calc.py]          │   test_calc.py   │
│ demo 2   │   [edit +3 −1]  [查看 diff]   │ ▸ tests/         │
│          │   [bash pytest] exit 0        │                  │
│          │                               │ 预览 / diff       │
│          │  ┌ 待审批：edit src/calc.py ┐ │                  │
│          │  │ [允许] [始终] [拒绝]      │ │                  │
│          │  └──────────────────────────┘ │                  │
│          │  [ 输入框…                  ] │                  │
└──────────┴───────────────────────────────┴──────────────────┘
```

**组件清单**（复用现有 34 个文件里的 Button/Markdown/SSE/reducer）：

- `AppShell`：三栏 + 顶栏 + 状态；
- `SessionList`：现有列表 + workspace 徽标 + 重命名；
- `WorkspacePicker`：新建会话时选根目录；
- `ChatView`：按 `turn_id` 分组；组头显示轮次/耗时/状态；
- `ToolCard`：按 `name` 分派 6 种展示（read/grep/glob/bash/edit/write），未知工具回退通用卡；
- `DiffView`：解析 unified diff，add/remove 行着色；
- `ApprovalBar`：粘在输入框上方，显示 path/command，三个按钮；
- `FileTree` + `FilePreview`：懒加载目录；文本预览 + 高亮；
- `Composer`：现有输入框 + 停止/发送；
- `SettingsPage`：现有厂商/别名/密钥 + 新增 `agent` 段（allowed_roots、max_rounds、timeout）。

**代码高亮**：MVP 用 `rehype-highlight`（轻，够用），不引入 Shiki/KaTeX；diff 自己渲染，不引 diff 库。

**状态**：继续用 TanStack Query + Zustand + `streamReducer`；新增 `files`/`file` 查询、`workspace` 状态；不做客户端 slot/插件系统。

### 3.7 接口与数据变更

| 变更 | 内容 |
|---|---|
| DB `sessions` | `+ workspace TEXT` |
| DB `messages` | `+ turn_id TEXT`（迁移 `004_messages_turn.sql`），按 `(session_id, turn_id, seq)` 建索引 |
| DB 新表 | 无（审批/授权沿用现有表） |
| `GET /api/v1/workspaces` | 返回 allowed roots + 一级子目录 |
| `POST /api/v1/sessions` | body 增加 `workspace`（可选，缺省取默认） |
| `GET /api/v1/sessions/{id}/files?path=` | 目录列表（name/type/size，跳过敏感/忽略项） |
| `GET /api/v1/sessions/{id}/file?path=` | 文本内容（≤1MB，二进制拒绝） |
| `GET /api/v1/sessions/{id}/messages` | 每条增加 `turn_id` |
| `POST /api/v1/chat/stream` | 服务端从会话取 workspace；不接受客户端传路径 |
| `POST /api/v1/chat/stop` | MVP 仍返回 501；停止靠客户端 abort（P1 再做服务端取消） |
| SSE | 复用现有事件；`tool.approval_required` / `tool_result` 增加 `meta`（diff/path/exit_code） |

`ToolOutcome` 增加 `meta: dict[str, Any] = {}`；`tool_result_item` 把它放进 `Item.vendor["meta"]`，`api.v1` 持久化到 `messages.meta_json`。

---

## 4. 工作包与估算

人日按“单人 + AI 辅助、含测试”估；依赖串行。

| ID | 工作包 | 交付 | 依赖 | 人日 |
|---|---|---|---|---|
| A1 | 工作区模型 | `agent` 配置、`workspace` 列、`GET /workspaces`、创建会话校验 | — | 2 |
| A2 | 工具执行上下文 | `ToolRuntime.execute(context=...)`、管线透传 workspace、`ToolOutcome.meta` | A1 | 1 |
| A3 | `read`/`glob`/`grep` | 三个只读工具 + 路径围栏 + 敏感文件过滤 | A2 | 2 |
| A4 | `write`/`edit` | 唯一匹配、diff、审批、结果元数据 | A3 | 2 |
| A5 | `bash` | 子进程、cwd、env、超时、进程组 kill、输出截断 | A2 | 3 |
| A6 | 提示词 | `kernel/prompt.py` + `AGENTS.md` 读取 + 注入 | A1 | 1 |
| A7 | 会话分组 | `turn_id` 迁移、持久化、消息接口 | A1 | 1 |
| A8 | 审批预览 | 审批事件带 path/command/old/new；拒绝回填 | A4/A5 | 2 |
| B1 | 三栏壳 | AppShell、workspace/model 顶栏、状态栏 | A7 | 2 |
| B2 | 对话 + 工具卡 | 按轮分组、6 种工具卡、diff、命令输出 | A3–A5, A7 | 4 |
| B3 | 审批条 | 粘性审批条、始终允许、刷新后恢复 | A8, B2 | 2 |
| B4 | 文件面板 | 文件树、预览、高亮、diff 标签 | A3, A4 | 3 |
| B5 | 设置/用量 | `agent` 段、模型/密钥、本轮用量 | A1 | 1 |
| C1 | 假模型 E2E | 脚本化 read→edit→bash→审批→完成 | A1–A8 | 2 |
| C2 | 安全测试 | 路径逃逸、敏感文件、超时、拒绝、未批准不执行 | A3–A5 | 1 |
| C3 | Playwright 冒烟 | 建会话→提问→审批→看 diff→刷新→继续 | B1–B5 | 2 |
| C4 | 文档/演示 | 5 分钟脚本、配置说明、已知限制 | 全部 | 1 |

合计约 **32 人日**；按每周 5 天、留缓冲，**6–7 周**。如果只做 MVP-0（A1–A6 + B1/B2 的最小对话，不做文件面板/分组/完整测试），约 **17–19 人日，3.5–4 周**。

### 4.1 两个里程碑

**M1：能改代码（第 4 周末）**

- 选工作区、提问，agent 能 `read/glob/grep`；
- `edit/bash` 弹审批，批准后执行；
- 对话里能看到工具卡与命令输出；
- 用真实仓库跑通“改一个文件 + 跑测试”；
- 验收：CLI/假模型 E2E 一条，真实模型手工一条。

**M2：日常可用（第 7 周末）**

- 文件树/预览/diff；
- 按轮分组、刷新恢复、待审批恢复；
- 设置页的 `agent` 段、用量显示；
- 安全测试 + Playwright；
- 验收：第 1 节的 7 条全过。

---

## 5. 质量门

1. `pytest` 全绿（现有 399 + 新增 ≥40）；
2. `ruff` / `tsc --noEmit` 干净；
3. `portico plugin check` 通过（新增 `tools.code` 清单）；
4. 新工具必须有契约测试：路径逃逸、二进制、超长输出、超时、唯一匹配、拒绝回填；
5. 假模型 E2E：不依赖真实密钥，脚本化 `read → edit → bash`，含一次拒绝；
6. Playwright：建会话 → 提问 → 审批 → diff → 刷新 → 继续；
7. 真实模型手工验证一次（智谱/ MiniMax 任一），记录在进度里。

---

## 6. 风险与取舍

| 风险 | 影响 | MVP 对策 |
|---|---|---|
| 审批 ≠ 沙箱 | 用户批准后命令可 `rm -rf` | cwd 限工作区 + 命令预览 + env 收敛 + 超时；P1 接 OS 沙箱 |
| 路径逃逸/符号链接 | 读写工作区外 | `resolve()` 后 containment 校验；测试覆盖 `..` 与 symlink |
| 大文件/大输出 | 撑爆上下文/UI | 读 1 MiB/10k 行、结果 32 KiB、行数上限、二进制拒绝 |
| bash 取消不彻底 | 留孤儿进程/继续写文件 | `finally` kill 进程组；超时与客户端 abort 两条路径都测 |
| 工具循环失控 | 无限调用/烧钱 | 默认不设硬上限；重复调用 3/5/8 次提醒 + 可选 `max_rounds` + 前端可停 |
| 审批挂起后刷新 | 卡片丢状态 | 现有 5s 轮询 `/tool-approvals`；MVP 保留 |
| 服务端停止缺失 | 关标签后上游才取消 | 客户端 abort 已能取消；P1 加 `/chat/stop` |
| SQLite 同步阻塞 | 并发卡顿 | 单人使用可接受；P1 改线程池/异步 |
| 无登录 | 本机任何进程可调 | 仅 loopback；对外暴露前必须加 token（P1） |
| 现有压缩裁掉工具结果 | 模型丢上下文 | 保留最近 8 条；P1 做摘要压缩 |

---

## 7. P1 备选（MVP 之后按痛点排）

1. 会话 fork / 编辑重发 / 分支；
2. 服务端 stop、断线重连宽限、多标签页同步；
3. 附件/图片、@ 文件、slash 命令；
4. MCP 宿主（接外部工具最快）；
5. 技能包（`AGENTS.md` 之外的渐进披露）；
6. 子 agent（`subagent` + 只读探索）；
7. dark mode / i18n / 快捷键；
8. 真正的进程沙箱；
9. 若仍要“像 DSH”，再评估复用 `dsh-client-*` 还是继续自研。

---

## 8. 需要拍板的 4 个点

1. **工作区**：每会话一个（推荐），还是全局一个？——推荐每会话，MVP 已按此设计。
2. **审批交互**：粘性审批条（推荐，简单）还是 DSH 式 composer takeover？
3. **`bash` 的“始终允许”**：MVP 要不要提供？——建议提供但二次确认；不提供则长任务会被审批打断。
4. **MVP-0 是否先上**：3.5–4 周版本能改代码但没有文件面板；还是直接做 6–7 周完整版？——建议先 MVP-0，用一周真实使用后再决定 M2 的范围。

> 这份清单刻意把“DSH 的 UI 一致”排除在外。如果它仍是硬指标，正确路径是复用 DSH 客户端或让 DSH 当宿主，而不是在这个 MVP 上继续加皮肤。

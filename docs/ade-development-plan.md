# ADE 开发计划

> 依据：《ADE 最小可用方案设计 v1》（2026-12-10），`docs/design/ade-design-v1.html`
> 基线：`main` @ `1f7ad15`——M0 全部 + 机制层 H-1～H-4 已完成，8 个插件、399 项 pytest、ruff/plugin check 全绿。
> 计划版本：v1.0（2026-12-10）
> 关联：MVP 范围 `docs/mvp-scope.md`、zgraph 集成 `docs/zgraph-integration.md`、zgraph 评估 `docs/zgraph-assessment.md`

## 1. 起点盘点

设计文档要求的「最小可用八件事」对照现状：

| 能力 | 现状 | 差距 |
|---|---|---|
| ① macOS 沙箱 | 无。`ScopedFS` 只有简单 containment；bash 工具不存在 | 新增 zgraph-tool-exec（L1）+ `tools.code` 插件 |
| ② Web 版 | 有（api.v1 + stream.sse + web 前端） | 增量改造 |
| ③ 美化 UI | 有基础三视图，非 ADE v2 设计语言 | 按 §4 重做皮肤与信息架构 |
| ④ 轨迹 | H-1 已有 `session_events` + turn 回放接口 | 补 turn/step/tool 事件类型与轨迹页 |
| ⑤ token 统计 | meter.sqlite 已有用量落库 | 补每 turn 用量行与上下文环 |
| ⑥ 每会话 worktree | 无。会话没有 workspace 概念 | 新增迁移 + worktree 管理 + 合并流 |
| ⑦ 设置页 | H-4 已有厂商/别名/密钥 + 写入器 | 增 `agent` 段与设置页扩展 |
| ⑧ 手机端 | 无适配 | <768px 单列 + 底部抽屉 + safe-area |

工具侧还缺 MVP 梳理过的六工具集（read/glob/grep/write/edit/bash）、工具执行上下文
（`ToolRuntime.execute(context=...)`）、系统提示词（`kernel/prompt.py`）。

## 2. 复用边界（沿用设计文档 §1）

- **Portico 出**会话/管线/Web/审批/计量/设置写入器——只做增量；
- **zgraph 出**沙箱与工具——L1：`zgraph-tool-exec` 辅助二进制（本地 `~/lczyzs/code/zgraph`，cargo 1.100 可构建），Python 侧保留可回退执行器；
- **DSH 出**设计 token / 轨迹交互 / 技能格式——只抄语义与样式，不引 Node 运行时。

三个「不引」：不引 DSH 客户端包；不引 zgraph 图内核/DSL/trace；不引第二套会话模型。

## 3. 里程碑与分支

设计文档 §6 的 W1–W6 排期映射为以下里程碑。每个里程碑一组合规分支
（`feat/<slug>`、`fix/<slug>`），合并前过 §6 质量门。

### M1 沙箱与工具就位（对应设计 W1 + MVP A1–A6，约 10 人日）

| 工作包 | 分支 | 交付 | 验收 |
|---|---|---|---|
| M1-a 会话工作区 | `feat/ade-workspace` | 迁移 003（`sessions` + `workspace/repo/branch/base_ref/worktree_status`）；`kernel/fs.py` 增 `WorkspaceFS`（zgraph jail 语义：拒 `..` → realpath → 前缀 → 敏感文件拒绝）；`agent` 配置段；`GET /workspaces`；`POST /sessions` 校验 workspace | 路径逃逸/symlink/敏感文件测试全绿；越权创建会话 400 |
| M1-b 工具执行上下文 | `feat/ade-tool-context` | `ToolRuntime.execute(context=...)`；管线把会话 workspace 透传给工具；`ToolOutcome.meta` 扩展并落库 | 假工具验证上下文传递；刷新后 meta 还在 |
| M1-c `tools.code` 插件 | `feat/ade-tools-code` | 六工具（read/glob/grep/write/edit/bash）Python 执行器：zgraph 上限常量、diff、唯一匹配、进程组 kill、输出截断、敏感文件默认跳过；审批沿用 tool_runtime | 路径逃逸拒绝；超时 kill；未批准不执行 |
| M1-d zgraph 辅助二进制 | `feat/ade-zgraph-exec`（zgraph 仓） + `feat/ade-tools-code-zgraph`（本仓） | `zgraph-tool-exec` crate（JSON stdin/stdout、`--list`、`--version`）；`tools.code` 增 zgraph 后端（`agent.zgraph_tool_bin`，版本校验，失败回退 Python 执行器） | 真实命令在 Seatbelt 下执行；helper 缺失时 `plugin check` 给出构建提示 |
| M1-e 系统提示词 | `feat/ade-prompt` | `kernel/prompt.py`：角色/工作区/工具规则/`AGENTS.md` 注入 | 注入顺序稳定；无指令文件时不注入 |

**M1 验收**：真实仓库上 `grep → read → edit（审批）→ bash pytest（审批）` 全链路；
工作区外读写、未批准命令一律拒绝。

### M2 每会话一个 worktree（对应设计 W2 + MVP A1 的 repo 部分，约 6 人日）

| 工作包 | 分支 | 交付 | 验收 |
|---|---|---|---|
| M2-a worktree 管理 | `feat/ade-worktree` | `WorktreeService`：创建（`git worktree add .ade/worktrees/<session> -b ade/<session>`）、列表、删除、失败降级目录工作区；会话创建接 `repo/base_ref` | 开会话出分支；worktree 外不可写 |
| M2-b 合并流 | `feat/ade-merge` | `GET /sessions/{id}/worktree`（状态/diff 统计/质量门）、`POST /sessions/{id}/merge`（`--no-ff`，合并前用户确认）、删除未合并先提示 | 合并后主分支可见；主分支始终可运行 |

### M3 UI 美化 v2（对应设计 W3 + MVP B1–B5，约 12 人日）

| 工作包 | 分支 | 交付 |
|---|---|---|
| M3-a 设计 token | `feat/ade-ui-tokens` | §4.3 v2 规范落地：单一 accent `#4176e6`、4 档字号、4/8/16/24 间距、light/dark 双语义 token |
| M3-b 三栏壳与对话 | `feat/ade-ui-shell` | AppShell（会话列表/主视图/右栏）、主视图 tab（对话/轨迹/用量）、顶栏瘦身（标题+分支+模型）、单行工具卡（diff/输出/退出码）、审批条、turn 分组 |
| M3-c 文件面板 | `feat/ade-ui-files` | 右栏「文件/Worktree」tab：文件树、预览、变更标记 |
| M3-d 设置页 | `feat/ade-ui-settings` | 厂商/别名/密钥卡片沿用 H-4；新增 `agent` 段（allowed_roots、worktrees_root、max_rounds、沙箱开关）；外观（light/dark/system） |

**M3 验收**：与设计文档 §4.6 效果图一致；新增厂商保存即生效；刷新恢复；审批挂起恢复。

### M4 轨迹 + 用量 + 移动端（对应设计 W4，约 9 人日）

| 工作包 | 分支 | 交付 |
|---|---|---|
| M4-a turn/step 事件 | `feat/ade-turn-events` | `turn.start/step.start/step.end/turn.end/tool.call/tool.result`；`messages.turn_id` 迁移 004 |
| M4-b 轨迹页 | `feat/ade-ui-trajectory` | turn/step 账本 + 计时总览（LLM/工具/TTFT）+ 记录检查器 |
| M4-c 用量页 | `feat/ade-ui-usage` | 每 turn 用量行（meter 扩展）、上下文环、会话总计与费用 |
| M4-d 移动端 | `feat/ade-ui-mobile` | <768px 单列、会话抽屉、底部审批抽屉、safe-area、16px 输入、≥44px 触控；Playwright iPhone 15 视口 |

**M4 验收**：一次真实任务完整可回放；token/费用可核对；iPhone 15 视口五界面无横溢、无输入缩放。

### M5 技能系统（对应设计 W5，约 4 人日）

| 工作包 | 分支 | 交付 |
|---|---|---|
| M5-a 技能运行时 | `feat/ade-skills` | SKILL.md 发现（worktree/.ade/skills → ~/.ade/skills → bundled）、目录注入 ≤4096 字、`skill` 工具 ≤32 KiB |
| M5-b 内置技能 | `feat/ade-bundled-skills` | office 系列（DSH MIT 抄录，留版权声明）、`ade-ui`（§4.1 全部技能正文 + §4.3 token）、`ade-worktree`、`ade-test` |
| M5-c 技能设置页 | `feat/ade-ui-skills` | 技能列表、启停、来源展示 |

**M5 验收**：「按 ade-ui 规范改组件」任务命中技能并产出合规 UI。

### M6 自闭环（对应设计 W6–W7，约 5 人日）

| 工作包 | 分支 | 交付 |
|---|---|---|
| M6-a 质量门 | `feat/ade-quality-gate` | edit 后 `pytest/ruff/tsc` 门禁；失败 agent 继续修（上限 N 轮）；全绿才允许合并 |
| M6-b 热重载闭环 | `feat/ade-reload` | 合并后触发插件/前端热重载；护栏：不自动 push、不改运行中服务配置、合并前 diff 确认 |
| M6-c 验收 | `test/ade-acceptance` | 设计文档 §8 清单 9 条全过；演示脚本与文档 |

## 4. 质量门（沿用 development-plan §6，全里程碑适用）

1. `uv run pytest` 全绿；新增/变更插件带契约测试；
2. `ruff` 无告警；前端 `tsc --noEmit` 干净；
3. `portico plugin check` 通过；
4. 涉及接口改动：Pydantic 模型 → 前端类型同步；
5. 沙箱/工具边界必须专项测试：路径逃逸、symlink、二进制、超时、进程组 kill、未批准不执行、敏感文件默认拒绝；
6. 真实模型手工验证一次并记录进度。

## 5. 风险与对策（摘自设计 §7 + 集成评估）

| 风险 | 对策 |
|---|---|
| 每工具一进程延迟 | 先测；>100ms 再做常驻模式 |
| hardlink 出 jail 的残余风险 | 沿 zgraph 口径文档化 |
| Linux 无 Seatbelt | fail-closed：bash 不注册；文件工具仍可 jail |
| worktree 并发/脏目录 | 创建失败降级目录工作区；合并前质量门 |
| 自闭环改坏运行中服务 | 只改 worktree；合并前 diff 确认；不自动 push |
| 密钥文件后端 | 沿用 0600 临时方案，M5 平台化时换钥匙串 |

## 6. 进度

- [x] M1-a 会话工作区（`feat/ade-workspace`，2026-12-10）：迁移 003（`sessions` + `workspace/repo/branch/base_ref/worktree_status`）；`kernel/fs.py` 新增 `WorkspaceFS`（zgraph jail 语义：词法拒 `..` → realpath → 组件级前缀 → 敏感文件默认拒绝 → 写入限普通文件、原子写）；内核配置新增 `agent` 段；`GET /workspaces`；`POST /sessions` 校验 workspace/repo 落在 `allowed_roots` 内并支持默认工作区。实测 `pytest` 439 项通过（新增 40）、`ruff` 无告警、`portico plugin check` 全部通过
- [x] M1-b 工具执行上下文（`feat/ade-tool-context`，2026-12-10）：`ToolResult`/`ToolOutcome.meta` 契约；运行时把管线组装的会话上下文（session_id + workspace）透传给提供者；api.v1 服务端注入会话工作区并剔除客户端伪造值；`tool.completed` 事件与 SSE `tool_result` 帧携带 meta；meta 落进 `messages.meta_json`。实测 443 项通过
- [x] M1-c tools.code 插件（`feat/ade-tools-code`，2026-12-10）：六工具（read/glob/grep/write/edit/bash）Python 执行器——zgraph 上限常量、统一 diff 进 meta、唯一匹配、env 收敛、进程组 SIGTERM→SIGKILL、敏感文件默认拒绝；write/edit/bash 走 tool.runtime 审批门；`process:spawn` 权限入内核正则。实测 470 项通过、plugin check 9 个插件全绿
- [x] M1-d zgraph 辅助二进制——Portico 侧（`feat/ade-tools-code-zgraph`，2026-12-10）：`tools_code_zgraph` 后端按 L1 协议（JSON stdin/stdout、`--list`、`--version`）调用 zgraph-tool-exec，版本校验防协议漂移；`write/edit` 的 diff 仍由 Portico 侧计算；helper 缺失或探测失败时回退 Python 执行器（fail-open 到回退，不阻塞启动）。用假 helper 完成 16 项契约测试。**zgraph 仓内的 Rust crate（`crates/zgraph-tool-exec`）已在本地 zgraph v0.5.0 检出中实现并构建**（2026-12-10）：crate 源码留在 zgraph 仓（未提交到 zgraph 上游、也不进本仓），本仓只提交 macOS arm64 预编译二进制 `plugins/tools_code/bin/zgraph-tool-exec`（4.0 MB，SHA256 `477b3690…0b23`）与 `NOTICE`/`BUILD.md`；`.zgraph` 符号链接进 `.gitignore`。真实集成测试 `tests/plugins/tools_code/test_zgraph_real.py` 覆盖 version/list、read/glob/grep、write/edit（含 Portico 侧 diff）、jail 逃逸拒绝；bash 需要非沙箱宿主（本会话嵌套 Seatbelt，测试自动 skip 并说明）
- [x] M1-e 系统提示词（`feat/ade-prompt`，2026-12-10）：`kernel/prompt.py` 纯函数组装 role / workspace / tool_rules / instructions 四个缺省块（`AGENTS.md`/`CLAUDE.md` 取第一个、8 KiB 上限、稳定排序命中提示缓存）；api.v1 在会话绑定工作区且请求未自带系统块时注入，注入进请求侧留痕可审计。实测 497 项通过

**M1 里程碑（沙箱与工具就位）完成**：工作区模型、工具执行上下文、六工具、zgraph 后端适配、系统提示词全部落地，质量门全绿。

- [x] M2-a worktree 管理（`feat/ade-worktree`，2026-12-10）：`kernel/worktree.py` 的 `WorktreeService`——`git worktree add <repo>/.ade/worktrees/<session> -b ade/<session> [base_ref]`，`.ade/` 写进 `.git/info/exclude` 本地忽略；失败降级为目录工作区（`worktree_status=degraded`）；状态接口返回脏标记、领先提交数与 numstat diff；绑定仓库的会话在 api.v1 建会话时自动开 worktree
- [x] M2-b 合并流（`feat/ade-worktree`，2026-12-10）：`GET /sessions/{id}/worktree`（分支/变更文件/提交数）、`POST /sessions/{id}/merge`（主仓库脏则 409，`merge --no-ff`，合并后置 `merged`）、`DELETE /sessions/{id}` 对未合并分支要求 `confirm=true` 并移除 worktree（分支保留）。实测 509 项通过、plugin check 9 个插件全绿
- [x] M3-a 设计 token（`main` 直提，2026-12-10）：v2 语义 token（light/dark、单一强调色、4 档字号、圆角/阴影/间距）、theme store（system/light/dark + localStorage + 跟随系统）、lucide 图标、Markdown/diff 样式、Button v2。vitest 5 例、tsc/build 通过（流程偏差：直接在 main 提交，后续里程碑都走分支）
- [x] M3-b 三栏壳与对话（`feat/ade-ui-shell`，2026-12-10）：左单行会话列表（搜索/hover 删除/相对时间）、瘦身顶栏（标题+分支+模型+三 tab+设置）、底部输入条（模型/工具/覆盖/黑色主操作）、单行可展开工具卡（diff 高亮、退出码、耗时）、审批内嵌行、用量页（会话总计+每条计量）、会话选择与模型持久化、`?session/?panel/?view/?settings/?theme` 深链
- [x] M3-c 文件面板（`feat/ade-ui-shell`）：新后端 `GET /sessions/{id}/files`、`GET /sessions/{id}/file`（WorkspaceFS 围栏、敏感与噪声跳过、二进制与 1 MiB 限制）+ 右栏文件树与文本预览、Worktree tab（分支/提交数/diff 统计/合并主操作）
- [x] M3-d 设置页（`feat/ade-ui-shell`，2026-12-10 补编辑能力；同日重构为 DSH 式布局）：外观（system/light/dark 开关）、沙箱与 agent 可编辑（允许目录/默认工作区/worktree 根/工具循环上限/bash 开关/质量门命令/技能目录），走唯一写入器 `write_agent`（语义校验 → `.bak` → 原子替换 → 相关插件重读）；厂商/别名/密钥沿用 H-4；`POST/PUT /settings/agent`。另：`agent.max_rounds` 改为工具循环的准绳（设置页改完下一轮生效），`tool.runtime.max_rounds` 仅在未配 agent 时回退。**输入框聚焦（2026-12-10）**：追加全局兜底——`input/textarea/select` 的 `:focus` 与 `:focus-visible` 一律 `outline: none`、边框回到 `--ade-line-strong`、无 box-shadow（按钮/链接的键盘 focus-visible 仍保留强调色轮廓）；
**输入框聚焦（2026-12-10）**：去掉输入框聚焦时的强调色边框/外发光——聊天输入框容器不再 `focus-within:border-accent`，设置页输入、模型搜索、会话搜索、覆盖面板字段统一移除 `focus:border-accent`，聚焦只保留文本光标。
**请求覆盖入口（2026-12-10）**：输入条上的「覆盖 · 未启用」文字改成纯图标（sliders），启用时图标变强调色并带一个小圆点；覆盖面板去掉顶部大段解释与字段 hint，只留标题与字段。
**品牌与输入（2026-12-10）**：应用名从 ADE 改为 **ZPortico**（侧栏品牌、页面 title、无会话时的标题），设置入口改为只显示放大的齿轮图标（去掉「设置」文字），聊天输入条**移除发送按钮**（Enter 直接发送，流式时保留停止按钮）。
**UI 精简（2026-12-10）**：清掉界面上的说明性文案（设置页页脚/路径/操作提示、空状态副标题、右栏 worktree/合并提示等）；模型选择不再暴露别名层（菜单只按厂商分组，触发器与行只显示模型名，旧别名自动解析成首个部署的 provider/model）；输入条去掉发送图标（只留「发送」文字）；发送键改为 Enter 直接发送、Ctrl/Cmd+Enter 换行（Shift 不再拦截，抽成 `composerKeys` 纯函数并有单测）。
**聊天页与模型选择对齐 DSH**：模型选择从顶栏移到输入条（DSH 的 model seat），顶栏只留标题/分支/视图 tab/设置；新增 `ModelMenu` 向上弹出的固定定位菜单——按厂商分组（默认/别名/厂商目录）、模型行只显示模型名与上下文窗口/免费标记、选中行打勾、超过 6 个选项出现搜索、↑/↓ + Enter 选择、Esc/点击外部关闭、空间不足自动翻到下方；触发按钮显示别名解析后的模型名；输入区收成一个圆角框（文本域 + 内部工具条），窄屏只保留模型/工具/图标发送，覆盖与上下文环收起；助手正文改为满宽，用户气泡略收窄。
**布局重构（v2）**：设置页从「一页平铺的大卡片」改为左导航（模型与密钥 / 沙箱与 agent / 技能 / 外观 / 高级）+ 单行列表 + 点行展开编辑，保存动作收进各区块标题右侧，原文预览与注释警告移入「高级」。**层次对齐 DSH（v3）**：模型页拆成「模型服务商 / 路由别名」子页——服务商是单行列表（状态点 / provider / key 状态 / N 模型 / 编辑·删除），点编辑打开**同一时间唯一的一张编辑器卡片**：API Key 为主字段（写入 0600 的 secrets，新服务商按 provider 派生密钥名，已有服务商沿用原引用名）、模型列表在卡内（自定义型号行 + 目录发现摘要）、base_url/models_url/备注/key 引用收进「自定义设置」折叠；新增服务商走同一张卡片；密钥不再单列一页，统一由服务商卡片管理，「高级」保留原文预览与密钥兜底列表；路由别名（Portico 特有）独立子页，仍是行 + 单卡编辑
- [x] M4-a turn/step 事件（2026-12-10）：管线发布 `turn.start` / `step.start` / `step.end`（含耗时、TTFT、本轮用量、文本量、工具数）/ `tool.call` / `tool.result` / `turn.end`（状态、时长、总用量）；api.v1 把轨迹事件在轮末按 seq 批量落库（`TRAJECTORY_SEQ_BASE`），取消/异常打断时补一条 `turn.end`；迁移 004 给 `messages` 加 `turn_id` 并回填用户/助手/工具条目；`list_events` 同毫秒落库按 seq 排序
- [x] M4-b 轨迹页（2026-12-10）：`TrajectoryView` 把事件流折成 turn → step → tool 账本：计时总览（LLM 时间/工具时间/平均首字节）、每轮标题与状态、step 行（耗时/TTFT/input→output）、tool 行（名称/路径/+−/exit code/耗时/状态）、点行展开记录检查器（完整 payload）；事件分页取全量（接口单页 200）
- [x] M4-c 用量页（2026-12-10）：新端点 `GET /sessions/{id}/usage/turns`（按 turn 聚合消息用量 + step 数，含会话总计）；用量页改为每 turn 一行（N 步 · in · out · 费用）与四个数值块；上下文环在目录能匹配到模型窗口时显示（别名/未发现时隐藏）；对话按轮分组显示「第 N 轮」分隔
- [x] M4-d 移动端（2026-12-10）：<768px 单列——会话列表为左抽屉、文件/Worktree 为右抽屉（点击遮罩关闭）、顶栏两行（标题行 + 分支与视图 tab 行）、输入框 16px 防聚焦缩放、触控目标 ≥44px、safe-area 底部留白、`viewport-fit=cover`；CDP 以 393×852（DPR2, mobile）实机视口验证无横向溢出
- [x] M5-a 技能运行时（`feat/ade-skills`，2026-12-10）：新增 `skills.ade` 插件——SKILL.md 解析（YAML frontmatter、kebab-case 名必须与目录一致、description ≤1024 字）、发现优先级 `<worktree>/.ade/skills` → `~/.ade/skills` → `agent.skills_dirs` → `bundled/skills`（单层不递归、同名先到先得）、目录注入（启用项、≤4096 字截断）、`skill` 工具按需加载正文（≤32 KiB 首尾截断）、启停覆盖存插件 SQLite；`on_llm_pre` 钩子注入 `skills` 系统块；api.v1 新增 `GET /skills` 与 `PUT /skills/{name}`（本机同源校验）
- [x] M5-b 内置技能（`feat/ade-skills`）：7 个 bundled 技能——`ade-ui`（v2 token + 规则，references 收录 ibelick/ui-skills 与 jakubkrehel/skills 的 MIT 正文并附 ATTRIBUTION）、`ade-worktree`、`ade-test`、`office` / `office-docx` / `office-pptx` / `office-xlsx`
- [x] M5-c 技能设置页（`feat/ade-skills`）：设置页「技能」区展示名称/描述/来源/许可/路径，一键启停（保存到插件库）并即时刷新
- [x] M6-a 质量门（`feat/ade-self-loop`，2026-12-10）：`WorktreeService.run_quality_gate` 在 worktree 里按 `agent.quality_gate_commands` 顺序执行并按项记录 exit code / 耗时 / 输出尾部 / 超时；结果按 HEAD sha 缓存到 api.v1 的 `quality_gates` 表；新增 `POST /sessions/{id}/quality-gate`；合并前自动跑门禁，未通过返回 409 + `details.gate`，主分支不动
- [x] M6-b 合并与热重载（`feat/ade-self-loop`）：`POST /sessions/{id}/merge` 在质量门通过后 `merge --no-ff`，按变更文件识别受影响的已启用插件并逐个 `reload_plugin`，返回重载结果与「内核改动需重启 / 前端改动需构建」提示；右栏新增质量门按钮、逐项结果（可展开输出）与合并报告
- [x] M6-c 验收（`feat/ade-self-loop`）：新增 `docs/ade-acceptance.md`（§8 九条逐项状态、自闭环 10 步演示脚本、证据命令、已知限制）；补「模型经 skill 工具加载正文」端到端契约。实测 561 项通过、10 个插件全绿

**M6 结论**：自闭环机制（质量门 → 合并 → 热重载）已可用；真实「用 ADE 开发 ADE」一整轮需要模型密钥后按验收文档 §2 手测。

## 7. UI 验收截图（2026-12-10，隔离网关 + Chrome 无头）

| 界面 | 截图 |
|---|---|
| 三栏壳（浅色） | ![三栏壳](assets/ade-ui-shell-light.png) |
| 对话 + 工具卡 + 审批 | ![对话](assets/ade-ui-chat-tools.png) |
| 文件树 | ![文件树](assets/ade-ui-files.png) |
| Worktree（分支/变更/合并） | ![Worktree](assets/ade-ui-worktree.png) |
| 用量 | ![用量](assets/ade-ui-usage.png) |
| 设置（外观 + 沙箱与 agent） | ![设置](assets/ade-ui-settings.png) |

## M7 Linux 沙箱与 Docker 部署（2026-12-10）

- **Linux bash 沙箱**：`plugins/tools_code/tools_code_linux.py` 用 bubblewrap 组装
  「只读根 + 工作区可写 + tmpfs /tmp + 独立 PID/IPC/UTS/Cgroup + 不共享网络 + 清空环境」；
  Python 执行器在 Linux 上默认套 bwrap，找不到时 **fail-closed**（不注册 bash），
  `agent.bash_sandbox=none` 才显式退化为「审批 + cwd + env」。
- **配置与 UI**：`AgentConfig.bash_sandbox`（auto / bwrap / none）贯通设置页 GET/PUT；
  设置页「沙箱与 agent」提供「启用 bash + Linux 沙箱模式」。
- **Docker**：多阶段 `Dockerfile`（node 构建 web → python:3.13-slim 运行，安装 bubblewrap/git）、
  `docker-compose.yml`（config/data/workspaces 挂载、healthcheck、容器内 bwrap 所需 seccomp/SYS_ADMIN）、
  `deploy/docker-entrypoint.sh` 首次种配置、`deploy/portico.container.yaml` 容器默认配置。
- **文档**：`docs/docker.md`（部署、目录、远程访问回环限制、沙箱验证、特权取舍、原生 Linux）。
- **验证**：在 Ubuntu 22.04 / Docker 29.9 的 `ali_hy` 上跑真机用例（见 acceptance §11）。

## CI：tag 自动发布镜像（2026-12-11）

- `.github/workflows/release-image.yml`：GitHub Actions，`push.tags: ['**']` 触发（跳过 tag 删除），
  Buildx 构建 `linux/amd64`，打上 Git tag 与 `latest`，推送
  `crpi-d990qy21vgojj2m7.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico`。
- 使用 `ALIYUN_ACR_USERNAME` / `ALIYUN_ACR_PASSWORD` 两个仓库 Secret；GHA 缓存加速重复构建；
  `provenance: false` 保持单 manifest。
- 文档：[docs/ci.md](ci.md)（ACR 仓库前提、Secrets、发布与拉取命令、本地复现）。

### 部署到 ali_hy（2026-12-11）

- 失败 tag `v0.1.0`–`v0.1.3` 已删除，只保留 `v0.1.4`；
- `ali_hy`（cn-heyuan）通过 **VPC 端点**拉取镜像：
  `crpi-d990qy21vgojj2m7-vpc.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico`
  （与公网端点 digest 一致：`sha256:4d6a6db0…`）；
- 部署目录 `/opt/zportico`：compose（`latest` + config/data/workspaces 挂载 +
  seccomp/apparmor unconfined + SYS_ADMIN + 日志轮转）、`update.sh`；
- 验证：容器 healthy、10 插件 active、web `<title>ZPortico</title>`、
  bwrap 0.8.0、设置写入生成 `.bak`、沙箱执行 `RO_OK / NO_NET`；
- 公网 8787 未在安全组放行；设置/密钥写入只接受回环 Host，建议 SSH 隧道。

### CI 首次成功（2026-12-11）

- `v0.1.4`：GitHub Actions 构建 + 推送 ACR 成功，同时更新 `latest`；
- 镜像压缩后约 210MB / 13 层，运行冒烟通过（health 200、10 插件、bwrap 0.8.0）；
- 关键改动：Buildx 只 `load`，由独立步骤 `docker push` 推 ACR（Buildx 直推会在
  `exporting to image` 阶段卡到 60 分钟超时）；登录改为显式 `docker login --password-stdin`；
- 失败历史：v0.1.0–v0.1.2 ACR 登录 401；v0.1.3 直推超时。

### 登录鉴权与 v0.1.5（2026-12-11）

- 新增单用户密码登录：`PORTICO_AUTH_PASSWORD` 开启；HMAC 签名 HttpOnly Cookie
  （默认 24h、改密即失效）、`/api/` 未登录返回 401、登录失败每 IP 每分钟 10 次限速；
- 前端登录页 + App 鉴权门 + 401 自动回登录；设置页「高级」可退出登录；
- 已登录时允许公网 Host 保存设置（仍校验 Origin 同源；实测同源 200 / 跨源 403）；
- `v0.1.5` CI 成功并部署到 `ali_hy`：密码存 `/opt/zportico/.env`（0600），
  不写入 `portico.yaml`；公网未登录 401、登录后设置可写、6 个厂商保留；
- 安全边界：HTTP 下密码与 Cookie 明文，公网建议 HTTPS 反代或 SSH 隧道；
  单密码共享，不是多用户权限系统。


## M8 工作区模型与项目（2026-12-11）

- 普通对话：默认工作区根下按 `sessions/<session_id>` 自动建目录，不再自动绑定 git；
- 项目：`projects` 表 + `/api/v1/projects`；创建时校验 allowed root、自动 clone/更新仓库；
  项目对话通过 `project_id` 归属，自动在项目仓库开 worktree；
- 界面：侧栏项目/对话分组、项目创建弹窗、项目内新建对话；顶栏无标题时回退项目名；
- 对话界面隐藏工具调用卡片，只在等待审批时显示；设置页手机端改为顶部横向导航；
- 测试：项目 clone/worktree、普通对话目录、工具隐藏、移动端 tabs。


### v0.1.6 部署与 CI 说明

- 功能（普通对话/项目/工具隐藏/手机设置）已部署到 ali_hy，镜像 `v0.1.6` + `latest`；
- 首次 CI 运行在公共 ACR 端点上卡在 439MB 依赖层（GitHub→阿里云跨境），
  已改在 ali_hy 用 VPC 端点构建推送并 `update.sh` 完成部署；
- Dockerfile 已拆分为「依赖层 + 源码层」，后续源码改动只推小层；
- 验证：容器 healthy、登录 401/认证、`/projects` 200、普通对话
  `/workspaces/sessions/<id>` 自动创建、6 个厂商保留。

### CI 修复：self-hosted runner（2026-12-11）

- 问题根因：GitHub 托管 runner → 阿里云公共 ACR 的 439MB 依赖层跨境上传超时；
  且 runner 在国内下载 `actions/*` 也很慢。
- 方案：在 `ali_hy` 注册 self-hosted runner（labels `self-hosted,linux,x64,zportico`），
  workflow 改为零 action 的纯 shell（git fetch + docker login/build/push），
  使用 VPC 端点与本地构建缓存。
- `v0.1.9`：CI success，镜像 `v0.1.9`/`latest` 与部署容器 digest 一致
  `sha256:ae43cc52…`；容器 healthy、登录 401、10 插件 active。
- 旧 tag `v0.1.6`–`v0.1.8`（CI 失败/卡住）已删除，保留 `v0.1.4`、`v0.1.5`、`v0.1.9`。

### 轨迹分页修复（2026-12-11）

- 现象：会话 10 轮，轨迹只显示 6 轮。
- 原因：会话有 1107 条事件，而前端轨迹最多翻 5 页（5×200=1000 条），第 7–10 轮被截断。
- 修复：`fetchTrajectoryEvents` 循环翻到 `next_cursor` 为空（上限 200 页防死循环），并补单测；
  本地用真实 1107 事件库验证轨迹显示 Turn 1–10。

### 会话重命名（2026-12-11）

- 后端 `PATCH /sessions/{id}` 一直支持改标题，但前端缺入口；
- 侧栏会话行新增铅笔按钮（触屏常显、桌面 hover 显示），双击标题也可进入编辑；
  Enter/失焦保存，Esc 取消；调用 PATCH 后刷新列表。

### 厂商模型行编辑修复（2026-12-12）

- 现象：厂商卡片点「＋ 添加模型」没有出现输入框。
- 原因：空行被写进 `extra_models` 字符串后，渲染时又过滤空字符串，新行立即消失。
- 修复：编辑器改用独立的 `extraRows: string[]` 状态，允许空行；保存时再 trim/过滤。
- 本地验证：新增行出现、输入并保存后 `PUT /settings/vendors` 200，`extra_models` 落库。

### 工具循环上限与 bash 修复（2026-12-12）

- 第 6 轮会话在 12 个模型/工具回合后停止：`agent.max_rounds` 默认 12，最后一轮
  `read` 被拦为“工具调用轮次已达上限，本次未执行”，因此没有最终回答。
- 根因之一是 bash 工具在部署环境不可用：扁平导入分支漏了 `in_container`，
  所有 bash 调用报 `name 'in_container' is not defined`，agent 改用 read 反复读文件，
  很快耗尽轮次。修复导入并补扁平导入回归测试。
- 复杂任务可在设置页把 agent.max_rounds 调高（1–100，下一轮生效）；默认仍为 12。

### 轮次上限提示与刷新定位（2026-12-12）

- 工具轮次耗尽时，除了前端隐藏的 tool result，还落一条用户可见的 assistant 提示：
  “本轮工具调用达到上限（N 轮）……可以回复「继续」或调高最大工具轮次”。
- 会话消息区在刷新、切换会话时自动定位到最新内容；流式增量只在用户本来位于底部时跟随，
  避免打断向上阅读历史。

### DSH 风格工具循环（2026-12-12 晚）

- `agent.max_rounds` 默认改为 **0 = 不限制**；正数仍可作为可选硬上限（1–100）。
- 增加 DSH 风格重复工具提醒：连续相同工具+参数第 3/5/8 次时，向下一请求注入系统提醒，
  只建议模型检查结果/换方法/结束，不阻断调用，不落用户消息。
- 移除上一版“轮次达到上限”的用户可见提示；显式设置正数上限时，只保留隐藏的 tool result。
- 取消工具循环对 `tool.runtime.max_rounds` 的回退，避免默认变成 4 轮。

### Goal 轮次上限（2026-12-23）

- goal 的 `max_goal_rounds` 默认改为 **0 = 不设固定轮次上限**；显式正数仍是可选硬上限。
- 自动 goal 的 `agent.auto_goal_max_rounds` 默认也改为 0（不再 `or 40`），自动 goal 不会
  因为默认值跑满就被硬停。
- 长任务的兜底改为既有机制：停滞看门狗（`stall_stop_rounds`）、单轮 token/费用预算、
  用户停止；`dangling_auto_continue_rounds`（默认 4）仍只用于“可疑收尾”的有限续行。

### 执行活动状态（2026-12-12 晚）

- 工具开始执行时后端发 `tool.start` SSE 事件；前端在生成期间显示紧凑活动行：
  当前工具（如“正在执行 bash…”）或“正在思考…”，加实时耗时；工具结果后回到思考状态。
- 工具调用正文仍隐藏，只有活动状态可见；待审批时显示“等待工具确认…”，审批卡照常出现。
- 后端/SSE/前端 reducer 均补 `tool.start` 契约测试。

- 补前端 SSE 解码：`tool.start` 之前落到 unknown，导致活动行仍显示“正在思考…”；
  v0.1.21 修复解码并补测试。

### 项目服务端同步（2026-12-12）

- 新增 `POST /projects/{id}/sync`：宿主机 `git fetch --all --prune` + `git pull --ff-only`。
- 侧栏项目行增加同步按钮（spinner），成功后提示新 HEAD；已有 worktree 不变，新会话使用新基线。
- 解决沙箱无外网 + `.git` 只读导致的“同步不了”；不放宽沙箱网络/写权限。

### agent 同步 worktree（2026-12-12）

- 新增审批工具 `git_sync`：宿主机 fetch，把远端默认分支合并进当前 worktree，不使用 force。
- 工作区必须干净；冲突自动 abort；同步后 agent 可继续读取新基线。
- 与项目同步按钮分工：`git_sync` 更新当前会话 worktree；项目按钮更新项目主仓供新会话使用。


### 自开发闭环计划（2026-12-12）

详见 `docs/self-dev-plan.md`。已开始 Stage 0：bwrap 遮蔽 `/data`、`/app/config`、`~/.ssh`；
`self_dev` 开启时强制质量门。

### worktree 状态改为 git 现状驱动（2026-12-15）

- 问题：同一会话 ship 过一次后，`worktree_status` 被写死成 `merged`，之后在该会话里的
  二次开发再也 ship 不出去（`409 没有活跃的 worktree`），删除会话时也不再有未合并守卫。
- 根因：`merged` 被当成终态写库，而它其实只是「此刻分支上没有主分支之外的提交」的快照；
  且 diff/领先提交数用会话创建时的 `base_ref` 当基线，ship 之后基线过期，第二轮开发会把
  上一轮已发布的改动重复算成「本次修改」。
- 修法：`WorktreeService.worktree_state()` 按 git 历史判定状态（有主分支之外的提交 →
  `active`；没有且确实合并过 → `merged`），`commits_ahead()`/`status()`/`diff_file()` 的
  基线改为主仓库当前分支；`_require_worktree_session()` 先按 git 现状校正缓存再判准入，
  `GET /sessions/{id}`、`GET /sessions/{id}/worktree` 顺手回写，删除守卫不再依赖缓存状态。
- 前端：`worktreeState.ts` 收口判定（`hasWorktree` / `isWorktreeMerged` / `worktreeTarget`），
  右栏与侧栏徽标以 git 现状为准，「已合并到 X」的目标分支由接口的 `target` 给出。
- 测试：内核 `test_state_follows_git_after_merge_then_new_commit`、
  `test_status_merged_only_counts_uncommitted_changes`；契约
  `test_ship_twice_in_same_session`、`test_delete_after_ship_then_new_commit_requires_confirm`、
  `test_ship_without_new_commits_says_nothing_to_release`；前端 `worktreeState.test.ts`。

### 输入条精简：去掉工具开关与请求覆盖（2026-12-15）

- 输入条底栏上的「工具 开/关」按钮与「请求覆盖」图标按钮都删掉；工具改为**恒开**——
  每轮请求照旧带上网关已注册的工具表（`GET /api/v1/tools` 的结果），只是没有「这一轮不用工具」这个选项了。
- 覆盖功能整条前端链一起删掉：`SessionOverridePanel.tsx`、`sessionOverrides.ts`（草稿/校验/本地存取）
  及其单测 `sessionOverrides.test.ts` 一并移除——入口没了，面板就是打不开的死代码；
  `ChatPage` 里对应的 state、载入/迁移 effect、发送时带的 `overrides` 也一并清掉。
- 网关侧的 `overrides` 协议**不动**（`POST /chat/stream` 仍然接受 `overrides`，后端契约测试保留），
  只是前端不再设置它；`web/src/api/types.ts` 里的 `RequestOverrides` / `ChatStreamRequest.overrides`
  作为协议镜像保留。
- 判据：`web/e2e/composer-trim.spec.ts` 两例——底栏没有工具开关与覆盖入口、每轮请求都带工具表。

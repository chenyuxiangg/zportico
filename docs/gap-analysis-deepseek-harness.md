# 对标 deepseek-harness 的差距分析

> 参考：<https://github.com/deepseek-ai/deepseek-harness>（默认分支 `master`，MIT，开发者预览期，18,588 次提交，55 个插件包）
> 核对时间：2026-12-09
> 目的：找出 Portico 相对成熟 agent harness 缺的能力，按「值不值」排出优先级。

## 0. 先对齐定位，否则差距会算错

两个项目都自称「一切皆插件」，但**主产品不是一回事**：

| | deepseek-harness（dsh） | Portico |
|---|---|---|
| 本体 | agent harness：模型只是插件之一，核心是 agent loop + 工具 + 沙箱 | 模型网关：核心是协议归一 + 路由 + 计量 + 插件内核 |
| 驱动方式 | 同一个运行时驱动 Web UI、ACP 服务、headless CLI 三种控制面 | REST 接口 + 一个 Web UI |
| 插件模型 | 配置层组合（cordis.yml 描述插件图，profile 分层） | 清单驱动（plugin.toml 声明能力/钩子/权限） |
| 语言 | TypeScript 95.6% | Python 3.11+ / React |

所以差距要分两层看：

- **机制层**：dsh 在「内核该怎么做」上比我们成熟的地方——这些该抄进 Portico 的内核。
- **能力层**：dsh 有、我们完全没有的产品能力——这些要看 Portico 要不要往 agent 方向走。

结论先说：**机制层有 6 项值得直接抄；能力层目前只有工具运行时值得优先做，其余应等网关定位明确再说。**

---

## 1. 机制层：dsh 领先、且我们真的缺的

### 1.1 会话事件流（可回放）— 缺口最大

**dsh 怎么做**：会话日志是只追加的 JSONL，模型看到的每一样东西都记进去——系统提示、推理、工具调用与结果、子 agent 调度、每一次上下文注入。Resume / fork / search / replay 共用同一事件流；快照测试可以在没有真实密钥的情况下回放整段轨迹（`packages/session`、`packages/session-query`）。

**我们现状**：`sessions` 与 `messages` 两张表，`messages` 只有 `content_json` 与 `usage_json`。**推理内容、工具调用事件、上下文注入都没有落库**（`plugins/api_v1/migrations/001_init.sql`）。后果：

- 模型当时「看到了什么」无法回答——审计、复现、排查都做不了。
- 后续做工具运行时、回放、无密钥的端到端测试，全都缺这块地基。
- 前端只能显示最终正文，推理折叠块是实时流的产物，关掉就没了。

**建议**：新增 `session_events` 表（`session_id, seq, type, payload_json, created_at`），在管线层把已经发出去的 `StreamEvent` 同步落库。会话详情接口按事件流回放，消息表降级为「事件流的物化视图」。

**工作量**：M 级（3–5 天）。**落地陷阱**：事件流的 `seq` 必须与 SSE 帧 `id` 一致，否则回放对不上帧；取消（客户端断开）会产生半截 turn，要定义「turn 封闭性」——这一条 dsh 有专门 ADR（`turn-enclosure-invariant`），我们还没有。

### 1.2 上下文压缩与溢出恢复 — 已落地（H-2，2026-12-09）

**dsh 怎么做**：独立的 `packages/compaction` 包，并有专门 ADR 讨论「压缩压力与溢出恢复」（`after-call-compaction-pressure-and-overflow-recovery`）。压缩是可选能力，两种触发：`pressure`（token 压力上升）与 `context-overflow`（上游确认溢出）；被遮蔽的内容只写日志、不进 surface。

**原状**：**完全没有**（全仓搜不到压缩或截断逻辑）。模型目录里主推的 GLM-5.2/5.3、DeepSeek 都是 1M 上下文，但网关不会压缩——长对话必然撞窗口。

**现在**：`kernel/compaction.py` 定义契约，`context.compaction` 插件实现（能力名 `context_compactor`）。
按 token 预算裁剪最旧的消息，系统块与工具定义原样保留，工具调用与结果强制成对；
上游报上下文溢出时自动压缩并重试一次；被裁内容写进事件流（`context.compacted`）。

**与 dsh 的取舍**：dsh 用模型把旧历史**摘要**成一条消息、并改写 session surface；
这里只做**裁剪**（丢掉最旧的消息），且只裁这一次请求——会话历史在库里仍完整，用户能翻到全部消息。
省掉一次模型往返与一次成本，代价是模型看不到早期细节；摘要式压缩归 M3 的 `memory.working`。

**落地陷阱（已踩）**：① 上下文窗口不能只信 LiteLLM 静态表——MiniMax-M4 查不到（官方 1M），
厂商的型号接口也不返回窗口字段，只能靠配置写死；② 裁剪的切点不能落在工具调用与结果之间，
否则上游报「tool_calls 未配对」；③ 溢出重试前必须清空已吸收的正文，否则客户端收到两段内容；
④ **单条消息可能比整个窗口还大**（用户贴一大段、工具返回巨量输出）——这时丢历史也没用，
必须截断那条消息的正文（对应 dsh 的 `compaction-tool-result-pruner`），只截文本、不截工具调用与结果；
⑤ **token 估算必须按真实厂商口径标定**——早期按「CJK 逐字 1 token」估，对智谱 glm-4.7 的中文
高估 1.66 倍（真实约 0.60 token/字），压缩因此过度裁剪、丢掉本可保留的历史；
按 0.60 标定后估算/真实 = 0.999。计量那边的兜底估算**故意保留高口径**（宁可多算钱），
压缩这边必须估准，两者不共用系数；
⑥ **上游报溢出的措辞比想象的多**——实测智谱是 `Prompt exceeds max length`（`BadRequestError`），
不在常见英文措辞里，标记表漏了就会让本该恢复的请求直接失败；
⑦ **溢出后只压一次不够**——配置的窗口可能本身就填错了（把 128K 的型号写成 500K），
此时「按窗口算的预算」完全失效，必须按**当前请求的实际大小**收敛，并允许多次递减重试
（实测两次才救回来：252007 → 113409 → 51040）。

### 1.3 工具运行时与审批门 — 能力层，但机制上也是内核该有的

**dsh 怎么做**：`packages/interaction`、`packages/guard`、`packages/generic-long-running-tool-runtime`；Web UI 明确支持 approval-gated tool calls（README：sessions, plans, and approval-gated tool calls）。

**我们现状**：`CanonicalRequest` 有 `tools` 字段，`llm.litellm` 能把厂商返回的 tool_calls 翻译成 `tool_call.delta` / `tool_call.done` 事件——**但没有任何执行器**。工具调用只被转发到前端，模型永远拿不到执行结果。没有审批端点（搜不到 approve / interrupt）。

**结论**：Portico 现在是「能传工具定义的网关」，不是「能跑工具的网关」。这是与 dsh 最大的产品差距。

**建议**：新增 `tool` 能力插件：工具注册表 + JSON Schema 参数校验 + 执行沙箱 + 结果回填（作为 `tool_result` 消息回灌）+ 人工审批卡（`on_request` 钩子挂起，外部确认后继续）。

**工作量**：L 级（1–2 周）。**落地陷阱**：审批挂起意味着一个 turn 要能跨 HTTP 请求存活，需要 turn 状态机（dsh 的 turn-enclosure-invariant 就是为这个）。

### 1.4 插件图解析与 profile 分层

**dsh 怎么做**：`cordis.yml` 描述插件的依赖与组合，启动时解析成有向无环图，**缺失、冲突、非法组合在启动时直接失败**，不回退到另一套组合（见 Python SDK 文档：Missing server rows, unresolved plugins, and invalid patches fail during startup instead of falling back）。还支持 profile 分层：base profile + 插件包 + patch，拼出不同运行时（minimal / standard / creator 三档）。

**我们现状**：`plugin.toml` 有 `requires` / `depends`，`portico plugin check` 会检依赖环（`src/portico/kernel/plugins.py:249`），这部分我们**不差**。但缺的是：插件图不是一等公民（没有全局解析与拓扑排序的产物），也没有 profile 分层——只有一个固定配置。

**建议**：中期做「配置 profile」：一个 YAML 里声明若干套运行时组合（插件集合 + 参数 + 能力绑定），启动时选一套。

**工作量**：L 级。**落地陷阱**：profile 组合爆炸后要能列出自检命令（dsh 的 Inspector 就是干这个的）。

### 1.5 配置平面：界面可编辑 + 写入路径唯一

**dsh 怎么做**：`packages/settings` + 三个 ADR（`config-plane-boundaries`、`web-config-plane`、`settings-write-path-integrity`），配置从界面可改，写入路径有完整性保证；Models 页里可以直接声明一个新 provider（`declaring-a-provider-from-the-models-page`），还会自动做端点探测（`draft-provider-endpoint-interrogation`）。

**我们现状**：刚做到热重载 + 顶栏「重载」按钮，**但配置仍然只能手改 YAML**，界面不能编辑、不能校验、不能声明新 provider。

**建议**：在现有 catalog 基础上加「设置页」：厂商增删改（复用刚做的 `vendors` 段）、模型别名编辑、密钥录入（写 `secrets.yaml`，保持 0600）。

**工作量**：M 级（3–5 天）。**落地陷阱**：密钥从界面写盘要保证权限不落到 0644；写配置与写密钥是两个原子性不同的目标，要分开处理。

### 1.6 多控制面：ACP 与 headless 模式

**dsh 怎么做**：同一个运行时驱动 Web UI、**ACP 自动化服务**、**headless CLI 一次性任务**；Python SDK 与 TypeScript SDK 投影同一套 agent loop 界面。

**我们现状**：只有 REST + Web UI，CLI 只有 `serve` / `version` / `plugin list|check`。

**建议**：按性价比排序——
1. **headless 任务模式**（CLI：`portico run "任务"`）——最便宜，立刻可用。
2. **ACP 服务**——给外部编辑器/agent 用，价值取决于生态。
3. 对外 SDK——我们是 REST，api_v1 已够，不急。

**工作量**：headless M 级；ACP L 级。

### 1.7 其余机制层细节（可后置）

| dsh 机制 | 包 / ADR | 我们的状态 |
|---|---|---|
| 类型化 ID（命名空间化） | `branded-ids` | 全部是裸字符串 ID，session id 传成 message id 不会被发现 |
| 工具结果外置（spill）+ 保留库 | `packages/spill`、`tool-result-retention-library` | 没有工具运行时，暂无从属 |
| 文件上下文作为事件门 | `file-context-as-event-gate` | 有 ScopedFS，但文件不进上下文事件流 |
| 长时运行工具 | `generic-long-running-tool-runtime` | 无 |
| 凭据分层（credentials.yaml + 用户环境层） | `credentials-yaml-and-user-environment-layer` | 密钥只有 0600 文件后端与 env 后端 |
| 请求级模型配置与凭证 | `request-level-llm-config-credentials` | 请求级只能选模型，不能给配置/凭证 |
| 增量 AST 渲染的 Markdown | `web-markdown-incremental-ast-renderer` | 前端是整块 Markdown 渲染，长回复会卡 |

---

## 2. 能力层：dsh 有、我们完全没有

| 能力 | dsh 包 | 我们的规划位置 | 判断 |
|---|---|---|---|
| 工具运行时 + 审批 | interaction / guard | 无（M1 只有 attachments） | **值得优先做**，见 1.3 |
| 进程沙箱 | sandbox（landlock / Seatbelt / ACL） | 只有 ScopedFS + 出网白名单声明 | 真要做 agent 再说 |
| 技能包（渐进披露） | skill | M2 里混在知识里 | 应独立出来，M2 偏知识 |
| 子 agent / 团队 | subagent / team / agent-scope-contexts / per-session-agent-presets | M4 编排里有 workflows/triggers，但没有「子 agent」抽象 | 等真要跑 agent |
| MCP 宿主 | mcp | M5 `feat/mcp-host` | **其实可以提前**：MCP 就是「把外部工具接进网关」最短的路 |
| LSP | lsp | 无 | 与网关定位弱相关 |
| Code Mode / PTC | ptc-runtime | 无 | 等工具运行时 |
| 浏览器 / 计算机操作 | browser-use / computer-use | 无 | 与网关定位弱相关 |
| 附件与文档 | attachment / document | M1 `feat/attachments` | 已排期 |
| 交互式确认 | interaction | 无 | 随工具运行时一起 |
| 计划 / 目标 / 待办 | plan / goal / todo | M4 有 workflows | 语义相近 |
| 任务调度 | jobs / schedule | M4 `feat/triggers-cron` | 已排期 |
| 存储 | storage | kernel/storage.py（SQLite） | 基础已有 |
| 身份与账号 | account / identity | M1 `feat/auth-session` | 已排期 |
| 遥测与反馈 | telemetry / feedback | M5 `feat/usage-dashboard` | 已排期 |
| 计划配置 | preset | models.yaml 别名 | 部分等价 |
| 插件包与扩展分发 | bundle / extensions / experimental | 无（插件靠手写目录） | 中期可做 |

---

## 3. 我们比 dsh 强 / 不一样的地方

1. **插件契约更严**。dsh 的插件模型偏「配置层组合」，我们要求清单显式声明 `provides` / `requires` / `hooks` / `permissions` / `secrets` / `egress`，还有出网白名单与密钥按名授权。网关场景下这是必要的，dsh 那套更适合单用户 agent。
2. **供应商目录是网关特有**。刚做的 `vendors` + catalog（动态发现、功能分类、免费标记）对应 dsh 的 `pi-ai-declared-provider-catalog` 与 Models 页声明 provider，思路一致。
3. **我们不承担 agent loop 的复杂度**。dsh 大量复杂度（loop、compaction、subagent 调度）对我们现阶段没有必要，抄过来只是负债。

---

## 4. 建议的优先级

> **决策（2026-12-09）**：项目最终形态定为 **agent harness**。本轮只做**机制层**，
> 能力层（知识、记忆、编排等）暂不管；机制层里 `1.4 插件图解析与 profile 分层`、
> `1.6 多控制面（ACP / headless）`**延后**，其余全部落地。
> 落地顺序与分支名见 `docs/development-plan.md` 的「H 机制层」一节。

按「对网关定位的价值 ÷ 工作量」排：

**P0 —— 网关本职，现在就有明显缺口**
1. **会话事件流**（1.1）——没有它，推理/工具调用/上下文注入都无法审计，后面的工具运行时与回放测试全缺地基。M 级。
2. **上下文压缩**（1.2）——长对话现在直接溢出，而我们在推 1M 窗口的型号，能力用不上。M 级。

**P1 —— 让网关从「转发器」变成「执行器」**
3. **工具运行时 + 审批门**（1.3）——L 级，但这是与 dsh 最大的产品差距。
4. **配置平面（设置页）**（1.5）——M 级，趁 `vendors` 刚落地时做最省力。

**P2 —— 生态与多控制面**
5. **MCP 宿主**——比 dsh 排在核心包更早对我们更合适：MCP 就是接外部工具的现成协议，能直接喂给上面的工具运行时。
6. **headless CLI + ACP**（1.6）。
7. **插件图解析 + profile 分层**（1.4）。

**P3 —— 真正往 agent 方向走时再说**
8. 技能、子 agent、进程沙箱、Code Mode、LSP、浏览器/计算机操作。

**破坏性变更预警**：P0 的事件流一旦落地，`messages` 表的写入路径与「会话详情」接口语义都会变；建议事件流先只追加不改读路径，稳定后再把 messages 降级为物化视图。

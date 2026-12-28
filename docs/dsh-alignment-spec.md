# Portico 对齐 DSH 规格：收件箱 / turn-step 状态机 / 工具捕获 / 消息标识

- 状态：**阶段 1、2、3 已实现**（阶段 1 已合入本地 main；阶段 2 与 keepInbox 补丁在 `feat/dsh-align-stage2`；阶段 3 在 `feat/dsh-align-stage3`）；阶段 4–6 未开工
- 范围：全量对齐——含 turn/step 持久状态机、会话事件库、工具按步骤捕获、消息标识化、失败收口、**前端一起改**
- 参照物：DeepSeek Harness 桌面版 **0.3.0-rc.2**（本机 `/Applications/DeepSeek Harness.app/Contents/Resources/app.asar`，2026-12-17 读取包级 README 与 `dsh/docs/subsystems/*.zh.md`；标注「源码」的条目取自归档内 TypeScript 源码）
- 起因：线上 riscv_sim「部署分析」会话的插入消息响应失败（收件箱派发不带工具定义 → 模型吐 DSML 文本标记），以及插话链路的五个缺陷

> 本规格的 DSH 事实都带出处；Portico 现状都带 `文件:行号`。读不到、没核实的一律进 §9，不当结论用。

---

## 0. 为什么要一次对齐到「事件库 + 持久 turn」

Portico 现在有**两份真相**：`messages` 业务表行（模型历史）+ `session_events` 事件流（回放/同步）。DSH 只有一份 append-only 日志，模型历史由 `deriveMessages()` 派生。

线上暴露的四个缺陷，本质是同一个结构性缺失的四个投影：

| 缺陷 | 结构性成因 |
|---|---|
| 收件箱派发丢工具（提示词 39 个工具、请求 0 个） | 工具集由调用方传入（`body.tools`），与提示词用的注册表是两个来源，且无校验 |
| `next_step` 插话永不派发、会跨轮复活 | 没有「轮次边界/步骤边界」的领取协议，也没有「已领取未消费」的落定与放回 |
| 领取即删行，崩溃后永久丢失 | 队列是可删表，不是事件 + 投影 |
| 插话不落库 / 占用助手气泡 id / 丢附件 | 插话不是日志里的一等条目，落库按「第一条 message」而不是按 role 归账 |

只补一行 `tools=` 能止血，但下一条内部派发路径照样会犯；只补「轮次结束时退回 next_turn」能修插话，但状态仍然存在可删行里，崩溃即丢。所以本规格按 DSH 的形状一次改到位。

---

## 1. DSH 机制对照（已核实）

### 1.1 会话日志与派生历史

| 机制 | DSH 做法 | 出处 |
|---|---|---|
| 唯一真源 | Session 是类型化 `SessionEvent` 的**仅追加日志**；LLM 消息历史从日志**派生**（`deriveMessages()`），不单独存储 | `dsh/docs/subsystems/core.zh.md` |
| 核心事件族 | 十三种：`turn/start`、`turn/end`、`step/start`、`step/end`、`user/message`、`system/message`、`assistant/message`、`assistant/attempt`、`tool/call`、`tool/result`、`request/header`、`request/context`、`session/end-seed` | `core.zh.md` |
| 派生历史 | surface 是派生历史的唯一来源；派生结果缓存 + 深冻结，纯尾部增长 O(新增节点) | `dsh/docs/subsystems/session.zh.md` |
| 投影 | 改内容的插件用 `@messageProjection` 标记事件并 `ctx.sessions.registerMessageProjection()` 注册纯处理器；状态投影用 `ctx.sessionProjections.register(definition)`（key + schema + 初始状态 + 同步 `apply(state, event)`） | `session.zh.md`、`dsh-session-projection/README.zh.md` |
| attempt 留痕 | `assistant/attempt` 保留失败/重试/取消/stream error attempt，**不进入模型历史** | `dsh-session/README.zh.md` |
| 崩溃修复 | `interruptedTurnClosers(events)` 返回关闭已存储日志中开放尾部轮次的事件，**不改写既有事件** | `dsh-session/README.zh.md` |
| 未知事件 | 日志中出现核心集合之外的事件类型时，读取方**拒绝整份日志**，除非该事件带 `ignorable: true` | `dsh-session/README.zh.md` |
| fork | `buildForkSeed(events, boundary)` 复制事件后放继承标记，并以 `forked` 原因关闭步骤与轮次 | `dsh-session/README.zh.md` |

### 1.2 存储（`dsh-session-persistence-sqlite`）

- 表：`sessions`（header 以 JSON 保存，字段作生成列）、`segments`（父 Segment + `base_seq`）、`segment_paths`（自身与全部祖先，插入触发器填充）、`events`（**每事件一行，键 `(segment_id, seq)`**）。
- 视图七个：`session_summary` / `session_events` / `session_llm_calls` / `session_tools` / `session_tool_calls` / `session_tool_results` / `session_compactions`。
- 派生表：版本不符或缺失时，打开后以有界事务**删除并从事件重新填充**；**派生抛异常或某行被拒只跳过该行，绝不让追加失败**。
- 并发：读者可与活跃写者共享；**每个 Session 只允许一个写者**（未找到显式上限数字）。
- 值压缩：存值 ≥1024 字符且压缩后更小时才 zstd 压缩（`codec` 0=JSON 文本、1=zstd）。
- 归档：`coldAfterDays` 默认 30，写 Zstandard-12 的 JSONL 帧到 `.segments/sessions.sqlite.cold/`。

### 1.3 turn/step 状态机

- **turn 是持久对象**：审批请求必须处于**尚未结束的轮次内**（轮次是持久日志的提交/回放边界）；挂起期间 turn 保持打开，审计对 `approval/asked` / `approval/decided` 必须成对提交。（`dsh/docs/subsystems/approval.zh.md`、`dsh-user-approval/README.zh.md`）
- **轮次边界**：先持久化打开轮次，再**原子领取**待处理的 next-step 输入与**一条**排队提示词；**步骤之间只领 next-step**。（`dsh-agent-loop/README.zh.md`）
- **步骤准入**：`agent/pre-step` 的 `reject` 不打开步骤；`enter` 给出在 `step/start` 之后追加的完整、带标识、冻结的消息批次。**最终决策省略的已领取消息保持已删除，领取后插入的输入留待后续边界**。（`core.zh.md`）
- **提交顺序**：接纳后的首次尝试先记 `step/start`，再跑 `agent/request` waterfall 与 `prepareCall()`；这两个异步阶段**看不到待提交的系统提示词与已接纳用户消息**，任一阶段取消都不提交这两者。
- **重试**：复用已提交历史，**不再次捕获工具**，也不重复组装、`agent/pre-step` 或用户消息准入。
- `agent/turn-stopping`：在轮次没有工具或 steering 后续时运行，**先于最后一次 steering 排空**；可通过 steer 让轮次保持打开。
- `agent/request-error`：监听器返回 `{ kind: 'retry' }` 且不调用 `next()` 即接管重试；默认 `undefined` 让失败保持终态。
- **模型选择投影**：`model/selection` 记录完整选择但**不进模型历史**；匹配的请求头清 `pending`，最近请求保留为 `lastUsed`。
- `agent/status` 的 `running` 覆盖整个驱动器排空区间，**不能证明某个轮次仍打开**。
- **收口**：事件/条目落库失败必须让本轮失败（补 `turn.end{status=failed, error.code=storage_error}` 并给客户端一帧 `error`），不能「执行继续、轨迹静默消失」；**关机（teardown）前先把运行中的轮次补成 `interrupted`**（`turn.end` + 助手说明 + 释放写租约），不再依赖下次启动对账（线上 2026-12-24 有一轮因此挂了一夜）。

### 1.4 工具

- **根注册表**：`ctx.tools.setRoot()` 安装，Agent 使用最近的根注册表。Native 根把该作用域看到的每个工具作为条目；PTC 根只在程序中绑定工具并提供唯一条目 `run_code`（PTC 下 `ctx.tools.getAll()` 就是 `[run_code]`）。
- **ToolStep**：每个模型步骤之前，AgentLoop 把 `ctx.tools.getAll(agent)` 捕获为一个 `ToolStep`，**冻结该步可见条目**；在下一步骤之前对同名替换后的工具、或模型响应期间新增的工具的调用，一律以 `UNKNOWN_TOOL` 失败。
- **模型可见 schema**：`projectToolSchema()` 用**显式允许列表**生成面向模型的 `ToolSchema`，执行与展示回调不泄漏给模型。
- **流水线顺序**：`tools/pre-execute` 瀑布 → 单调守卫 → `tools/execute` → `tools/post-execute` 瀑布 → `projectContent` → `finalizeContent` → `tools/result`。
- **并发**：`parallel` 可与兄弟重叠；`exclusive` 独占并构成排序屏障；默认上限 10。
- **结构化错误**：`ToolErrorInfo { name, code, reason? }`。审批未授予 → `ApprovalError`（`APPROVAL_REJECTED` / `APPROVAL_CANCELLED` / `APPROVAL_UNAVAILABLE`）；取消 → `AbortError`（`ABORTED` / `ABORTED_BEFORE_DISPATCH`）；超时 → `TOOL_TIMEOUT`；未知工具 → `ToolNotFoundError`（`UNKNOWN_TOOL`）；上下文缺失 → `TOOL_CONTEXT_UNAVAILABLE`。
- **spill**：超过 `maxInlineTokens` 的结果替换为首尾内容 + spill 地址；保存失败时**保留原始内联结果**，不把成功的调用变成 `isError`。

### 1.5 队列与 steering

- **事件化**：每次 inbox 变更提交一条规范化 `agent/inbox/spliced` 事件，投影注册表**同步折叠**，`Session.append()` 返回时实时投影已反映该 splice。载荷含 `target` / `start` / `removedCount?` / `inserted` / `outcome?`（源码：`dsh-agent-loop/src/inbox.ts`）。
- **通知**：插入发 `agent/inbox/inserted { message }`；领取是**不带 outcome 的纯删除**并发 `agent/inbox/claimed { message, turn }`；普通删除带 `outcome: 'canceled'` 并发 `agent/inbox/discarded { message }`。
- **领取协议**：步骤边界用纯删除 splice 移除拟进入步骤的批次（全部 next-step + 轮次边界一条 next-turn），**不发 discarded**，随后逐条发 claimed。
- **放回（returned input）**：轮次在 `step/start` 前因失败或保留队列的 Stop 而结束时，inbox 在循环记录 `turn/end` **之前**把已领取的整批消息**按领取顺序放回 next-turn 队首**；放回的输入等待正常唤醒。步骤开始、轮次被阻止或正常结束、清空队列的取消都会**落定领取**。中断轮次恢复时在 `agent/created` 前放回为未开启步骤领取的消息；fork 保留父会话队列但**不放回**父轮次留下的未开启领取。
- **`keepInbox`**：保留排队与 steering 项，**仍中止活跃 turn**，且不记取消 splice。
- **标识与校验**：`MessageId` 在两个待处理列表之间唯一；重建 fold 拒绝不安全或越界的 splice 坐标与跨列表重复标识，并**用事件 seq 指出格式错误的历史**。
- **steering 语义**：空闲 driver 开启轮次；运行中的 driver 在**下一步骤边界**消费。
- **goal round 的排队条件**：只在轮次**真正结束**后排队。审批/提问挂起（`turn.end{suspended=true}`）的轮次还开着（判据 9），且会话里存在待处理审批/提问时也不续行——否则新轮次会立刻把悬空调用收口成「已取消」，等于替用户取消了那个等待（线上案例：`sess_ebc226ac28b04bac` 的一条 `ask_user` 提问被 goal round 顶掉）。

### 1.6 API 准入（`dsh-api-session-controller`）

- **整批校验**在解析 Agent 或追加 Session 事件**之前**：content 必须含非空白文本或附件，否则 `gateway/bad-request`。
- **单飞**：含图片的准入按 agent 串成一条 promise 链（源码：`src/agent.ts` / `src/commands.ts`）。
- **路由快照**：用 `agent.model.current()` 取当前选择并查图片能力；不支持图片抛 `MODEL_DOES_NOT_SUPPORT_IMAGES`。准入**保留已保存路由**，不按目录可用性阻断发送，由请求执行报告凭据缺失或模型不可用。
- **附件**：经 `ctx.attachments.admitPromptContent` 落地，凭证来自注入的 `fileUploads` Host 服务。
- **入队顺序**：`mode === 'steer'` → `agent.steer(message)`，否则 `agent.followup(message)`，随后 `binding.commit()`。
- **队列模式**：空 `prompt.content` 仅在普通 Session 空闲、最新失败符合继续条件且使用 queue 模式时请求新轮次。
- **重试幂等**：`requestId` 在准入前后多次检查，已提交则直接返回原接受结果；Host 把它回显为 durable user source 的 `rpcId`，并保留在 inbox 投影中。
- **重放不重跑**：同一 `rpcId` 的重放只回 `duplicate` + `done{finish_reason=duplicate}`，不再用原 `generation_id` 重新生成——重跑会以同一个 `turn_id` 从 `seq 1` 重写事件，撞 `(session_id, turn_id, seq)` 唯一索引。
- **失败码**：`session/attachment-invalid`、`session/agent-busy`、`session/model-unavailable`、`session/not-found`、`session/queue-item-not-found`、`session/steer-unavailable`、`session/writer-held`、`session/conflict`。

### 1.7 审批

- 请求必须处于未结束的轮次内（idle 或轮次之间会在审计前抛错）。
- 结果词汇闭合且 **fail-closed**：`allowed-once` / `rejected` / `cancelled` / `unavailable`；缺失、不负责该请求、抛异常或不合规的应答者产生 `unavailable`，而非放行；`never` 策略确定性地 `rejected`，不分发任何应答者。
- 待审批状态通过 `ctx.uiSession.registerPendingInteraction(precedence)` 发布，`ctx.uiSession.pendingInteractions` 只读暴露；**进程本地投影**，浏览器重连后由所属 Remote waterfall 重放仍未完成的请求。
- 恢复只恢复策略与轮次状态，**不恢复待处理应答的 Promise 或一次性授权**，也不重新提交问题或重复运行时副作用。

### 1.8 客户端会话状态（`dsh-client-ui-session-status`）

- 每个 `SessionStatus` 四个字段：`running` / `pendingInteraction` / `completionUnread` / `completionFailed`。
- `pendingInteraction` 就是 `ctx.uiSession.pendingInteractions` 为该会话发布的**同一个对象**。
- `completionUnread`：有手动未读标记，或最近完成轮次超过已读轮次；`completionFailed`：会话未读且最近完成轮次以本宿主观察到的执行错误结束。
- 阅读记录放在**宿主内存 Map**，只由 `turn/end` 事件和主动标记更新；重启宿主或重载插件丢弃全部记录，历史按已读处理；`readTurn` 只向前推进，上限是提交位置与已知完成位置的较小值。

---

## 2. 目标架构（Portico 侧）

### 2.1 会话日志：一份 append-only 真源

- 新增 `session_log_events`（**每事件一行**，会话内 `seq` 严格递增，键 `(session_id, seq)`），承载 DSH 的十三种核心事件 + 扩展事件（`agent/inbox/*`、`approval/asked|decided`、`model/selection`、`context/compacted` 等）。
- `deriveMessages()` 成为**唯一**模型历史来源：`messages` 表降级为派生（视图/投影），不再接受直接写入。派生结果缓存 + 深冻结。
- 投影注册：消息投影（改内容）与状态投影（inbox、modelSelection、pendingInteraction）分开注册，fold 必须同步完成。
- `assistant/attempt` 承载失败/重试/取消/stream error，**不进模型历史**——Portico 现在这类信息散在 `session_events` 与失败标记消息里。
- 崩溃修复用「合成关闭事件」（对齐 `interruptedTurnClosers`），**不改写既有事件**；现有 `_reconcile_interrupted`（`plugins/api_v1/portico_api_v1.py:1962`）改为基于日志尾部生成关闭事件。
- 未知事件类型：读取方拒绝整份日志，除非事件带 `ignorable: true`（防止老客户端写进新字段被静默吞掉）。

### 2.2 存储

- 表：`sessions`、`segments`（父 + `base_seq`）、`segment_paths`（触发器填祖先）、`events`。
- 视图：`session_summary` / `session_events` / `session_llm_calls` / `session_tools` / `session_tool_calls` / `session_tool_results` / `session_compactions`。
- 派生表版本不符或缺失 → 打开后有界事务删除并从事件重建；**派生失败只跳行，绝不让追加失败**。
- 并发：**每会话单写者**（现在 `ConcurrencyGate` 只保证「同一会话只允许一个生成」，`src/portico/kernel/pipeline.py:117`；要扩到写句柄语义）。
- 值压缩与归档见 §8 未决项（本批默认不做，保留字段与开关位）。

### 2.3 turn/step 持久状态机

- **turn 变成持久对象**：跨 HTTP 请求、跨审批挂起、跨断线存活。现有 `_Turn` 是内存 dataclass（`src/portico/kernel/pipeline.py:220`），挂起即结束流（`:1414`、`:1578`），靠客户端带 `tool_decisions` + `tool_resume` 再发一次请求续跑——这条路径改成「turn 仍打开，step 继续」。
- **轮次边界**：先持久化打开轮次，再**原子领取**「全部 next-step + 一条 next-turn」；**步骤之间只领 next-step**。
- **步骤准入**：引入 `pre-step` 决策点（`reject` 不开步骤；`enter` 给出 `step/start` 之后追加的完整冻结批次）；被最终决策省略的已领取消息保持已删除，领取后插入的输入留待后续边界。
- **提交顺序**：`step/start` → request waterfall → `prepareCall()`；这两个异步阶段**看不到待提交的系统提示词与已接纳用户消息**，任一阶段取消都不提交。
- **重试**：复用已提交历史，不重新捕获工具、不重复组装与准入。
- **`turn-stopping`**：轮次没有工具或 steering 后续时运行，先于最后一次 steering 排空；steer 可让轮次保持打开。
- **`request-error`**：监听器可返回 `retry` 接管重试；默认保持终态。
- **模型选择投影**：`model/selection` 不进模型历史；匹配请求头清 `pending`，最近请求留 `lastUsed`；轮次内每步固定同一路由（对齐 `dsh-acp` 的路由快照绑定）。
- `running` 语义对齐：覆盖整个排空区间，**不能证明某个轮次仍打开**（Portico 现在的 `/status` 需要相应调整）。

### 2.4 工具：host 捕获 + 同源

- **根注册表**：`ctx.tools.setRoot()` 等价物；本批只做 Native 根（每个工具一个条目），PTC（`run_code`）不做。
- **ToolStep**：每个模型步骤前捕获 `tool_runtime.list_tools()` 为一个冻结的 `ToolStep`；**提示词的 `tool:*` 块与 `req.tools` 都从这一份派生**（现在提示词来自注册表 `:4389`，请求来自 `body.tools` `:4374`）。
- **移除客户端声明工具**：`ChatRequest.tools`（`plugins/api_v1/portico_api_v1.py:1052`）不再作为来源；`_run_inbox_turn`（`:4229`）、审批恢复、续行、任何内部派发**天然拿到同一份工具集**。
- **步骤外失效**：对已被替换/新增的工具的调用以 `UNKNOWN_TOOL` 失败（现在是执行侧才发现 `resolve()` 为 None，回一条 `unregistered` 结果）。
- **模型可见 schema**：`projectToolSchema()` 等价物，用显式允许列表生成，执行与展示回调不泄漏。
- **流水线**：`tools/pre-execute` → 单调守卫 → `tools/execute` → `tools/post-execute` → `projectContent` → `finalizeContent` → `tools/result`。
- **并发**：`parallel` / `exclusive` 语义 + 默认上限 10（Portico 现在**没有**工具级并发，只有全局并发槽）。
- **结构化错误**：`ToolOutcome` 从 `status` + `error` 字符串升级为 `{ name, code, reason? }`，码表对齐 DSH（`APPROVAL_REJECTED|CANCELLED|UNAVAILABLE`、`ABORTED|ABORTED_BEFORE_DISPATCH`、`TOOL_TIMEOUT`、`UNKNOWN_TOOL`、`TOOL_CONTEXT_UNAVAILABLE`）。
- **spill** 见 §8（本批不做；已有 `tool_result_pruner`）。

### 2.5 队列与 steering：事件 + 投影

- **删除 `session_inbox` 表**（`plugins/api_v1/migrations/009_session_inbox.sql` + `012` 的 `items_json`），改为 `agent/inbox/spliced` 事件 + 同步投影；投影同时推导**队列**与**已领取**。
- 载荷：`{ target, start, removedCount?, inserted, outcome? }`；通知：`agent/inbox/inserted` / `claimed { message, turn }` / `discarded { message }`。
- **领取**：纯删除 splice，不发 discarded，随后逐条 claimed；**领取不再删行**，因此崩溃后仍可恢复。
- **落定与放回**：步骤开始 / 轮次被阻止或正常结束 / 清空队列的取消都会落定领取；轮次在 `step/start` 前结束 → 整批按领取顺序**放回 next-turn 队首**再记 `turn/end`。
- **`keepInbox`**：显式取消语义——用户主动停止默认丢弃排队输入并记一次 splice；保留队列时仍中止活跃 turn。
- **标识与校验**：`MessageId` 跨两队列唯一；重建拒绝越界坐标与重复 id，并**报出错事件 seq**（不许静默丢）。
- **附件**：入队前持久化（对齐 `admitPromptContent`），插话与 next-turn 走同一份 items（现在 `take_steering` 只取 `text`，`plugins/api_v1/portico_api_v1.py:1776`）。
- **取消 `/inbox/claim` 端点**（`:3436`）：DSH 没有「交给客户端自己发」的语义，移除或改为只读。

### 2.6 消息标识化与落库归账

- 插话、注入、goal round、排队提示词统一为**带标识的 user 消息**；落库按 role 归账：**只有 `role=assistant` 的条目能占用助手气泡 `message_id` 与 `usage`**（现在 `_on_llm_completed` 对第一条 `message` 型条目套用 `pending["message_id"]` 且不看 role，`plugins/api_v1/portico_api_v1.py:2397`）。
- 用户消息带 `rpcId`（请求幂等标识），重试按 `requestId` 判重（已提交直接返回原接受结果）。
- UI 回显以事件为准：本地提交回显保留到 durable 消息到达（对齐 `pendingSubmissions` / steering echo）。

### 2.7 API 准入

- 整批校验（非空白文本或附件）在解析 Agent / 追加事件**之前**。
- 单飞：含图片的准入按会话串行。
- 路由快照：`model.current()` + 能力检查（不支持图片 → `MODEL_DOES_NOT_SUPPORT_IMAGES`）；**准入不按目录可用性阻断发送**，由执行期报告凭据缺失或模型不可用。
- 入队顺序：`steer` / `followup` → `commit()`。
- 队列模式：空 content 仅在空闲 + 最新失败可续 + queue 模式时请求新轮次。
- 失败码表对齐 DSH 的 `session/*` 集合。

### 2.8 审批

- 审批请求必须处于**未结束的轮次内**；`approval/asked` 与 `approval/decided` 成对提交。
- 结果词汇 fail-closed：`allowed-once` / `rejected` / `cancelled` / `unavailable`（缺失、不负责、抛异常、不合规 → `unavailable`，绝不放行）；`never` 策略确定性 `rejected`。
- 待审批作为**进程本地投影**发布，重连后由所属 waterfall 重放；恢复只恢复策略与轮次状态，**不恢复 Promise 或一次性授权**，不重复副作用。

### 2.9 客户端状态

- `SessionStatus` 四字段：`running` / `pendingInteraction` / `completionUnread` / `completionFailed`；`pendingInteraction` 与服务端发布的是同一个对象。
- 阅读记录放**宿主内存**，只由 `turn/end` 与主动标记更新，重启即丢（是否照搬见 §8）。

### 2.10 兜底（DSH 没有、但本批必须留）

- 模型输出里的工具调用标记（DSML 等）**不得算 `completed`**，按三级处理：①完整块先解析回真正的 `tool_call` 直接执行（`agent.markup_parse_recover`，判据见 `kernel/tool_markup.parse_dsml_calls`）；②解析不了就清洗正文（标记换占位，**坏范例不进历史**）并自动重试一次（`agent.markup_retry_limit`）；③重试用尽才判失败并写明原因。DSH 靠 host 捕获工具 + header 记录活跃工具来避免，但 Portico 侧模型会退化成文本标记，必须有独立判据；标记原文只进 `turn.markup` 事件与日志。
- 内核断言：`tool:*` 提示块与 `req.tools` 必须同源一致，不一致直接失败（**绝不发出「提示词说有、请求里没有」的请求**）。

---

## 3. Portico 现状 → 目标 delta

| 领域 | 现状（文件:行号） | 目标 |
|---|---|---|
| 工具来源 | `request_tools = list(body.tools)`（`plugins/api_v1/portico_api_v1.py:4374`）；`_run_inbox_turn` 不传 tools（`:4229`）；`ChatRequest.tools` 默认空（`:1052`）；提示词用注册表（`:4389`） | host 按步骤捕获 `ToolStep`，提示词与 `req.tools` 同源；移除客户端声明 |
| 插话取用 | `_take_steering`（`src/portico/kernel/pipeline.py:654`）唯一调用点 `:1468`，位于 `if not phase.outputs: return`（`:1417`）之后；挂起 `:1414`、passthrough `:1408`、goal-round `continue` `:1400`、停滞收尾都不取 | 轮次边界原子领取、步骤边界只领 next-step；所有收尾路径落定或放回 |
| 插话服务 | `take_steering` 只返回 `text`，丢 `items`（`plugins/api_v1/portico_api_v1.py:1776`）；steer 端点无前置条件（`:3423`）；`/inbox/claim` 交给客户端即删（`:3436`） | 带标识消息 + 完整 items；steer/followup 语义 + `keepInbox`；移除 claim-by-client |
| 队列存储 | `session_inbox` 表（`migrations/009`、`012` 的 `items_json`）；`claim_inbox` / `claim_all` 读后即删（`portico_api_v1_store.py:801`、`:822`）；`claimed_at` 列存在但未使用 | `agent/inbox/spliced` 事件 + 同步投影；领取可恢复；重建校验报出错 seq |
| 消息落库 | `_on_llm_completed` 第一条 `message` 型条目占用助手气泡 id 且不看 role（`:2397`）；插话/goal round 无独立标识 | 带标识 user 消息；只有 assistant 占用气泡 id 与 usage |
| turn | `_Turn` 内存 dataclass（`pipeline.py:220`）；挂起即结束流（`:1414`、`:1578`），靠 `tool_decisions` + `tool_resume` 再发一次 | turn 持久、跨请求/审批/断线存活；`step/start` → waterfall → `prepareCall()` 提交顺序 |
| 事件与历史 | `session_events`（`migrations/002`，轮内 seq）+ `stream_seq`（`010`）；`messages` 业务表（`001`/`002_tool_items`/`004`）——两份真相 | 一份 append-only 日志 + `deriveMessages()` 唯一历史 + 派生表/视图 |
| 工具并发与错误 | 无工具级并发（只有全局并发槽 `pipeline.py:117`）；`ToolOutcome` 用 `status` + `error` 字符串（`portico_tool_runtime.py:405` 起） | `parallel` / `exclusive` + 上限 10；`{ name, code, reason? }` 码表 |
| 前端 | 收件箱文案「本轮结束后自动发送」（`web/src/features/chat/ChatPage.tsx:1259`，对插话不成立）；按 `state.messageId` 命中即撤流式块（`:625`）；无 next_step→next_turn 降级；同步流已有 `stream_seq` 游标（`useSessionSync.ts` / `syncFold.ts`） | 队列/steering 回显以事件为准；状态四字段；气泡按 role 归账；降级与 `keepInbox` 语义 |

---

## 4. 破坏性变更清单（已确认全部接受）

1. **移除客户端声明工具**：`POST /api/v1/chat/stream` 的 `body.tools` 不再决定工具集（请求体字段保留但忽略，或直接 400——见 §8）。
2. **`session_inbox` 表删除**，改为事件 + 投影；`/inbox` 系列端点语义变化（steer/followup、`keepInbox`、移除 claim-by-client）。
3. **`messages` 表降级为派生**，不再接受直接写入；`/messages` 分页、回放、失败重放（`test_api_v1_failure_replay.py`）全部改为读派生历史。
4. **turn 变持久对象**：审批挂起不再结束轮次；`tool_decisions` / `tool_resume` 续跑路径改为轮次内继续；`/status` 的 `running` 语义变化。
5. **工具错误结构变化**：`ToolOutcome` 升级为结构化错误码，前端工具卡（`ToolCallCard.tsx`）与失败展示（`messageFailure.ts`）跟着改。
6. **前端一起改**：收件箱 UI（插话标记、降级、`keepInbox` 提示）、气泡按 role 归账、状态四字段、同步折叠新增事件类型（`syncFold.ts` 的 `REFRESH_ONLY` 集合要扩）。

---

## 5. 迁移方案

- **事件日志**：新增 `session_log_events`（或复用 `session_events` 加列），把历史 `messages` 行按发生顺序转成 `user/message` / `assistant/message` / `tool/call` / `tool/result` 事件，seq 取现有 `messages.seq`；`session_events` 的轨迹行作为 log-only 事件保留（不进派生历史）。
- **队列**：把 `session_inbox` 现有行转成 `agent/inbox/spliced`（`target` + `inserted`），随后删表；`claimed_at` 非空的行按「已领取未落定」处理，迁移时**放回 next-turn 队首**（不要静默丢）。
- **派生重建**：迁移后跑一次全量重建，校验派生消息数与旧 `messages` 行数一致；不一致必须报错并停（不许带病上线）。
- **回滚**：迁移脚本提供反向（事件 → `messages` 行 + `session_inbox` 行），并在 CI 里跑一次「迁过去再迁回来字节级一致」的用例。
- **停服窗口**：会话库体积在线上已到 153MB（`api_v1.db`），全量重建需要停服；按仓库既有纪律走 `scripts/slim-request-traces.py` 那类停服脚本的路子。

---

## 6. 判据清单（只增不删，每条要有独立观测点）

| # | 判据 | 独立观测点 |
|---|---|---|
| 1 | 任何入口（HTTP chat / 收件箱派发 / 审批恢复 / 续行 / 未来内部派发）拿到的工具集与根注册表逐项一致 | FakeLLM 收到的 `req.tools` + 提示块名单 |
| 2 | `tool:*` 提示块与 `req.tools` 不一致时内核报错，不发请求 | 内核异常 + 无上游调用 |
| 3 | 轮次任何收尾路径后，不存在「已领取未落定」条目 | 事件投影重建结果 |
| 4 | 轮次在 `step/start` 前结束 → 已领取整批按领取顺序回到 next-turn 队首 | 事件序列 + 队列投影 |
| 5 | 插话以 `role=user` 落库，不占用助手气泡 id，不带 usage | 落库行 + 前端气泡 id 匹配 |
| 6 | 带附件的插话不丢图 | 派发轮次的 items |
| 7 | `MessageId` 跨两队列唯一；重建遇越界坐标/重复 id 报错并给出出错事件 seq | 重建函数返回值 |
| 8 | 模型输出工具调用标记（DSML 等）时该轮不得 `completed`：能解析就复原执行，否则清洗 + 重试一次，仍命中才失败 | 轮次状态 + 落库正文（占位）+ `turn.markup` 事件 |
| 9 | 审批挂起期间 turn 仍打开；`approval/asked` 与 `approval/decided` 成对 | 日志事件配对检查 |
| 10 | 审批结果 fail-closed：缺失/不负责/异常/不合规 → `unavailable` | 审批结果枚举 |
| 11 | 工具错误带结构化 `{ name, code }`，码表与 DSH 对齐 | `ToolOutcome` 字段 |
| 12 | 派生表版本不符时删除重建；派生失败只跳行、不让追加失败 | 注入一个必失败的派生 |
| 13 | 每会话单写者：并发写第二个写者必须失败而不是静默乱序 | 并发用例 |
| 14 | 迁移可逆：事件 → 旧表 → 事件，字节级一致 | 迁移脚本往返 |

> 纪律：红了只能放宽预算、延长等待或修判据，不许改被测对象；判据要改就拆成可判别的多条，不许删。

---

## 7. 分阶段落地（每阶段可独立上线）

1. **阶段 1｜止血 + 硬不变量**：内核断言（判据 2）+ 所有入口工具集一致（判据 1）+ 标记兜底（判据 8）。改动最小，立刻把静默降级变成响亮失败。
2. **阶段 2｜队列事件化**：inbox 事件 + 投影 + 领取/落定/放回 + `keepInbox` + 附件不丢（判据 3–7）。这一步单独就能根治插话那批缺陷。
3. **阶段 3｜消息标识化 + 落库归账 + 工具结构化错误**（判据 5、11）。
4. **阶段 4｜turn/step 持久状态机** + 审批在轮次内存活（判据 9、10）。
5. **阶段 5｜会话事件库**：一份日志 + `deriveMessages()` + 派生表/视图 + 崩溃修复（判据 12–14），含迁移与回滚。
6. **阶段 6｜前端对齐**：队列/steering 回显、状态四字段、气泡归账、同步折叠扩展。

阶段 2 与 5 的顺序可对调，但 4 依赖 5 的日志语义（turn 是提交/回放边界），建议 5 先于 4 或同期。

---

## 8. 需要拍板的未决项

> 阶段 2 开工前已拍板（2026-12-17）：第 1–5 项按「只留 segments 表结构，其余不做」执行；
> 第 6 项定为**传了就 400**；第 7 项定为**移除**。停止时的队列语义也已拍板：`keep_inbox`
> 省略即丢弃（对齐 DSH），见 §10 第 5 条。

1. **segments / segment_paths 与 fork**：DSH 有，Portico 无 fork 需求。建议表结构照搬、起步只有一个 segment，fork 后续启用——是否同意？
2. **值压缩与归档**（zstd ≥1024 字符、`coldAfterDays=30`）：本批是否做？线上 `api_v1.db` 已 153MB。
3. **PTC 根注册表（`run_code`）**：与本次缺陷无关，建议不做。
4. **spill**：建议不做（已有 `tool_result_pruner`），或作为阶段 3 的可选项。
5. **阅读记录不持久化**：DSH 存宿主内存、重启即丢。Portico 是否照搬（还是持久化到会话库）？
6. **`body.tools` 的处置**：直接移除字段，还是保留但传了就 400（便于老客户端显式报错）？→ **已定：保留字段但传了就 400**（含空数组）。
7. **`/inbox/claim` 端点**：移除，还是改成只读查询？→ **已定：移除**。

---

## 9. 未核实 / 未覆盖（不当结论用）

- DSH 的「每 Session 写者上限」只有定性表述（单写者），**没有找到显式数字**。
- DSH 派生表的**具体表名与版本号原值**未找到（视图名可见 `llm_calls` / `tool_calls` / `tool_results` / `compactions`）。
- `agent/inbox/spliced` 的 `SessionEventMap` 声明位置未定位，载荷字段是从 `dsh-agent-loop/src/inbox.ts` 的构造点与 fold 反推的。
- `dsh-api-session-controller` 的「单飞 / 路由快照 / 载荷」细节**只有源码可证**，文档没有专门章节。
- `dsh-session-store` 的 `validateSessionLog` 行为未通读；`dsh-tool-registry-ptc` 只读了前 45 行。
- DSH 压缩对 surface 的替换、subagent 目录投递等相邻机制未纳入本规格。
- Portico 侧「工具级并发」目前完全缺失，引入 `parallel`/`exclusive` 的实际影响面未评估。

---

## 10. 阶段 2 实现记录（与规格的偏离与取舍）

阶段 2 = 队列事件化（判据 3、4、6、7）。落地时的取舍：

1. **旧表 `session_inbox` 保留、不 DROP**。存量行在启动时转成 `agent/inbox/spliced` 事件后清空；
   新代码不再读写它。理由是回滚安全：回滚到上一版时老代码会 `DELETE FROM session_inbox`，
   表没了会让「会话正忙时发消息」整条路径 500。真正 DROP 留到新队列稳定上线之后。
2. **投影表 `inbox_projection` 是纯缓存**：每次变更先追加事件，再按事件折叠整体覆盖投影；
   `list()` 直接读事件折叠结果。代价是每次变更都要重放该会话的收件箱事件（量级：几十条）。
3. **「放回」的判据比 DSH 早一步**：DSH 在 `step/start` 提交时才把领取的输入写进历史；
   Portico 的用户消息在 `_prepare_turn` 就落库了，所以 runner 那条路径的判据是
   「用户消息落库前失败 → 放回」，落库后即落定。
4. **轮次边界只领一条 next-turn**，next-step 在步骤边界与轮次收尾时领取。
   DSH 的「轮次边界原子领取全部 next-step + 一条 next-turn」留给阶段 4（turn 持久状态机）。
5. **停止语义**（已拍板）：`POST /chat/stop` 的 `keep_inbox` **省略即丢弃**——用户主动停止默认
   丢弃排队输入，逐条记 `agent/inbox/discarded`；`keep_inbox=true` 才保留队列。丢弃时已经在
   某一轮手里的领取**落定**而不是放回（`settle_all_claimed`，DSH：清空队列的取消会落定领取），
   并在承载轮次的任务结束前不再领新的插话、放回一律改成落定——否则取消后的「放回」会把用户
   明确不要的输入塞回队首。意图随被取消的任务结束而清掉，不影响之后的正常放回。
6. **`body.tools` 传了就拒**（含空数组）：前端已不再发送，`/inbox/claim` 已移除。
   补充（2026-12-24）：拒绝的形状改成 `409 client_outdated` + 「请刷新页面」文案——
   线上唯一会带 `tools` 的，是内存里跑着旧构建、一直没刷新的标签页（案例
   `sess_c54b91c2b82a4bad`），按参数错误回 400 用户没法照做。协议版本见
   `src/portico/kernel/protocol.py` 与 `web/src/lib/protocol.ts`（两边由
   `tests/kernel/test_client_protocol.py` 钉住），前端也不再对 4xx 自动续传。
7. **同步通道**新增 `agent/inbox/*` 六种事件（`SYNC_DEFAULT_TYPES` + `SYNC_RAW_TYPES` +
   前端 `syncFold.ts` 的 `REFRESH_ONLY`）。

---

## 11. 阶段 3 实现记录（消息标识化 + 落库归账 + 工具结构化错误）

阶段 3 = 判据 5、11。落地时的取舍：

1. **只有 `role=assistant` 的条目能占用助手气泡 id 与 usage**。以前 `_on_llm_completed`
   取「第一条 `message` 型条目」，不看 role——注入进来的 user 消息（插话 / goal round）
   会顶掉这一轮的回答气泡，还把整轮 usage 挂在自己头上。现在按 role 判。
2. **注入的 user 消息带自己的标识**：插话用收件箱条目 id（`inbox_xxx`），goal round 用
   `goal_<uuid>`，老式能力（只给文本）用 `steer_<uuid>`。一条入队条目拆出多条时用
   `<entry_id>:<序号>`，避免多条落库撞成同一个消息 id。
3. **工具错误结构化**：`ToolOutcome.error` 从字符串改成 `ToolFailure{name, code, reason?}`；
   `tool_result_item` 把它写进条目的 `vendor.error`，SSE 的 `tool_result` 帧也带上。
   码表：DSH 对齐的 `APPROVAL_REJECTED|APPROVAL_CANCELLED|APPROVAL_UNAVAILABLE`、
   `ABORTED|ABORTED_BEFORE_DISPATCH`、`TOOL_TIMEOUT`、`UNKNOWN_TOOL`、
   `TOOL_CONTEXT_UNAVAILABLE`，加 Portico 自己扩展的 `INVALID_ARGUMENTS`（参数不合
   schema）、`TOOL_FAILED`（工具执行抛异常）与 `HUMAN_INPUT_CANCELLED`（提问没等到
   回答就被新消息顶掉）——前两类 DSH 放在工具实现内部消化，但 Portico 的运行时必须
   把失败回灌给模型；最后一类不能复用 `APPROVAL_CANCELLED`，否则界面上一条提问会
   显示成「审批被取消」。
4. **provider 自己的 `[code]` 前缀不再只活在文本里**：运行时把它提取到
   `meta.provider_code`（工具自己的码不进网关的 outcome 码表）。
5. **对账补的条目补上 `vendor`**：以前它没有 `vendor`，界面按 `vendor.status ?? 'ok'`
   会把「崩溃后结果未知 / 还没开始执行」显示成**已完成**。现在带
   `vendor.error.code`（`ABORTED` / `ABORTED_BEFORE_DISPATCH`）与 `status=error`。
6. **界面按码判别**：新增纯函数模块 `web/src/features/chat/toolFailure.ts`（码→中文 +
   从 `vendor` 读结构化错误），工具卡用它显示失败原因；历史气泡（刷新后）也读同一份
   `vendor.error`，不再只靠 `vendor.status`。
7. **没做：用户消息的 rpcId 幂等**（重试按 `requestId` 判重、已提交直接返回原接受结果）。
   `ChatRequest` 现在没有幂等标识，重发会多落一条用户消息。要判重就得有独立的
   「已提交请求」存储，留给阶段 5 的事件库一起做（事件日志天然能按 rpcId 查重）。

---

## 12. 阶段 5 实现记录（会话事件库 + 派生历史 + 单写者 + rpcId 幂等）

阶段 5 = 判据 12（派生重建与容错）、13（每会话单写者）、14（迁移可逆），
外加阶段 3 遗留的 rpcId 幂等。落地时的取舍：

1. **另起 `session_log_events`，不复用 `session_events`**。两张表的 seq 语义不同：
   `session_events.seq` 是轮内序号（还混用负数与偏移基数）、`stream_seq` 是同步游标，
   日志要的是「会话内严格递增的 `log_seq`」。挤进一张表会逼着所有读取方按 `type`
   猜该用哪列排序，而且 `session_events` 的「未知类型拒绝整份日志」规则会把流式增量
   也拖进判定。分工是：`session_events` 管同步/回放/轨迹（不动），
   `session_log_events` 管模型历史。
2. **`messages` 降级为派生投影，但表名与读取点不改**。写入路径只有 `add_item` 一处，
   改它「先追加日志、再物化一行」即可；约 20 处读取点（分页、回放、`failure_replay`、
   历史拼装）继续读 `messages`，语义不变。这样「一份真源」达成了，而没有为了纯粹
   去动 20 个调用点冒回归风险。`rebuild_messages()` 能随时把投影按日志全量重算，
   并有 `derived_state.version` 版本戳。
3. **派生器版本戳放在 `derived_state` 而不是 schema 版本里**。它描述的是**派生结果**
   的格式：换一版 `derive_messages` 就要重建一次，DDL 可以完全不变。版本不符或缺失
   → 打开后删除重建（判据 12）；`_derive()` 对单条坏事件只记日志并跳过，绝不抛异常
   让追加失败（判据 12 的后半句）。
4. **升级路径不依赖手工脚本**。`setup()` 里的 `_bootstrap_derived()` 会逐会话检查：
   有 `messages` 没有日志 → 先按 `scripts/migrate-session-log.py` 同一套规则回填成
   事件，再重建；有新库 → 什么都不做；版本不符 → 重建。所以老库直接升级也能用，
   脚本只是「停服窗口里想一次做完」的加速通道。
5. **写者租约是库级的，不是进程内的**。`ConcurrencyGate` 只保证「同一会话只允许
   一个生成」；`session_writers` 表 + `SessionLog.lease()` 把这条不变量落到库里：
   第二个写者拿到 `WriterConflict` 而不是静默乱序（判据 13）。租约 30 分钟过期，
   进程崩溃后可被接管；同 owner 可重入（整轮持锁期间逐条落库不会自撞），
   异常路径也释放（`finally`）。
6. **rpcId 幂等落在日志上**。`ChatRequest.metadata.rpc_id` 由客户端给；
   `session_log_events.rpc_id` 有唯一索引兜住重复。重试时 `_prepare_turn` 查回原事件，
   **跳过用户消息落库**并沿用原 `turn_id`，`submitted_requests` 记住原接受结果。
   不带 `rpc_id` 的请求行为完全不变（幂等是可选增强）。
7. **迁移可逆（判据 14）**：`scripts/migrate-session-log.py forward|backward`。
   两个方向都只搬运既有字段（`content_json` / `meta_json` / `usage_json` / `created_at`
   原样保留，不补默认值），因此往返后 `messages` 每一列字节一致——用例
   `test_migration_roundtrip_is_byte_identical` 逐列比对。
8. **未知事件类型拒绝整份日志**（对齐 DSH）：`CORE_EVENT_TYPES` 白名单之外的类型，
   除非载荷带 `ignorable: true`，否则 `events()` 抛 `UnknownEventType` 并带出错
   `log_seq`。

### 测试

| 文件 | 用例数 | 覆盖 |
|---|---|---|
| `tests/plugins/api_v1/test_api_v1_session_log.py` | 21 | 派生/投影一致、版本重建、坏事件跳行、单写者（含重入与过期接管）、未知事件类型、rpcId 幂等、迁移往返字节一致（判据 12/13/14） |
| `tests/plugins/api_v1/test_api_v1_rpc_idempotency.py` | 4 | 同 rpcId 重试不重复落库、不同 rpcId 各落一条、无 rpcId 行为不变 |
| `tests/plugins/api_v1/test_api_v1_log_bootstrap.py` | 2 | 老库升级自动回填日志并重建、版本过期启动即重建 |

后端 `pytest` 1035 passed（基线 1010 + 新增 25），`ruff check` 全通过。

### 仍然没做的（阶段 4、6 及本阶段的已知缺口）

- **阶段 4（判据 9、10）未开工**：`approval/asked` 事件还没有真正发出（只在日志层
  白名单里占位）；`_Turn` 仍是内存 dataclass，审批挂起仍靠 `tool_decisions` +
  `tool_resume` 重发请求续跑；没有 `pre-step` 决策点，也没有「轮次边界原子领取
  全部 next-step」。
- **阶段 6 前端对齐只做了一部分**：`syncFold` 已含 `agent/inbox/*`、收件箱文案已改，
  但「状态四字段」「按 role 归账的气泡降级」「`next_step → next_turn` 降级」还没做。
- **`session_inbox` 旧表仍未 DROP**（阶段 2 的取舍，为回滚安全）。
- **投影每次变更全量重放**（阶段 2 的取舍，量级几十条，未做增量折叠）。
- **本批未合并、未推送、未发布**，线上仍是 0.1.93 的旧行为。

---

## 13. 阶段 4 实现记录（审批在轮次内存活，判据 9、10）

1. **审批事件落到会话日志，且成对**。`ToolRuntime` 新增 `on_approval(kind, approval)`
   观察者：首次创建审批记录 → `asked`，用户决定 → `decided`，被新消息顶掉而过期
   → `decided`（带 `status=expired`）。api.v1 把它写进 `session_log_events` 的
   `approval/asked` / `approval/decided`。只发一次 `asked`：同一轮重跑时的重复判定
   不再产生孤儿 asked。
2. **同步审计，不走异步总线**。审批状态必须在 `decide()` / `decide_approval()`
   返回之前就落库；走异步事件总线会有「挂起已建立、日志里还没有 asked」的窗口，
   配对检查会漏判。所以 api.v1 在 `ctx.runtime.approval_audit` 上注册一个同步钩子，
   事件总线仍订阅一份作为保底，两条路径靠 `(call_id, type, status)` 幂等去重。
3. **挂起期间 turn 保持打开**。管线在挂起时仍会发一条 `turn.end`
   （`suspended=True`），那条**不算轮次结束**：不删 resume marker、不注销轮次归属，
   并在日志里补一条 `turn/suspended{reason: awaiting_approval}`。于是「这一轮还开着」
   可以纯靠日志判定：有 `turn/suspended`、没有收口的 `turn/end`。
4. **审批事件的轮次归属**。`_approval_turn` 记「会话 → 当前打开的轮次」，
   审批事件按它归档到同一轮（不是 `state` 合成轮次），所以审计能按轮次查。
   轮次真正收口（completed/failed）时清掉。
5. **fail-closed 判定集中在 `_approval_block()`**（判据 10）。只有
   `status=approved` 且属于**本会话**、决定值合规的记录才放行；其余一律拦下并区分码：
   `denied` → `APPROVAL_REJECTED`（用户明确说不）；记录缺失 / 跨会话 / 查询异常 /
   状态不明 / 决定值不合规 / `expired` → `APPROVAL_UNAVAILABLE`。
6. **只对走过审批的调用 fail-closed**。这是实现时踩到的坑：第一版对所有调用都要求
   审批记录，结果 10 个测试红——没要求审批的工具本来就没有记录，把「查不到」当
   不可用会把所有工具拦死。现在由管线通过 `context["approval_required"]` 显式告诉
   执行侧「这次调用是否经过审批判定」。**没有用新的 kwargs**：`context` 是既有的
   dict 参数，外部 runtime 实现（测试里的假 runtime）不会因为多一个 kwargs 就崩。

### 测试

`tests/plugins/api_v1/test_api_v1_approval_audit.py` 15 例：

- 判据 9：挂起写 asked 且无 decided、批准后 asked/decided 成对、每条 asked 最多
  一条 decided 且 call_id 能对上、挂起在日志里留 `turn/suspended` 且审批事件与该轮
  同 turn、轮次归属登记与收口清除。
- 判据 10：approved 放行、记录缺失不可用、跨会话不可用、查询异常不可用、
  denied 是 rejected 不是 unavailable、expired 是 unavailable、决定值不合规不可用、
  状态不明不可用、未走审批的调用照常执行、标记需要审批却无记录时执行侧拦下。

## 14. 阶段 6 实现记录（前端对齐）

1. **状态四字段**（`web/src/features/chat/sessionStatus.ts`）：`running` /
   `pendingInteraction` / `completionUnread` / `completionFailed` 四个正交字段，
   `busyKind()` 把「等人确认」与「正在生成」分开——单靠 `isStreaming` 会把审批挂起
   显示成「正在生成」，用户以为模型还在想，其实是在等你点按钮。四字段都是纯函数
   派生，可独立单测（判据要有独立观测点）。
2. **气泡按 role 归账**（`bubbleLedger.ts`）：流式块只有在「id 命中且
   `role === 'assistant'`」时才撤。以前只按 id 命中就撤，注入的 user 消息（插话、
   goal round）会让正在流式生成的回答被整块撤掉、界面变空。这是阶段 3 后端 id 归属
   修复的前端对应一半。
3. **插话降级语义**（`inboxSemantics.ts`）：`next_step` 只在轮次还活着时才能插进
   当前轮；轮次已结束时它实际等同于 `next_turn`。界面把「提交时的意图」与「现在的
   实际行为」分开表达，降级条目单独标色并提示「本轮已结束，改为下一轮」。
   摘要文案由 `inboxSummary()` 生成，不再写死「本轮结束后自动发送」。
4. **同步折叠已覆盖收件箱事件**（阶段 2 起就有，本阶段确认）：`syncFold.ts` 的
   `REFRESH_ONLY` 含 `agent/inbox/spliced|claimed|settled|released` 等。

### 测试

`web/src/features/chat/sessionStatus.test.ts` 16 例 + `bubbleLedger.test.ts` 6 例：
四字段正交性、审批挂起不显示成生成中、未读/失败/取消的互斥、插话降级与摘要文案、
assistant 才撤流式块（user/tool 命中不撤）。

## 15. 全阶段完成状态

| 阶段 | 判据 | 状态 |
|---|---|---|
| 1 止血 + 硬不变量 | 1、2、8 | 已完成（早前批次） |
| 2 队列事件化 | 3–7 | 已完成（早前批次） |
| 3 消息标识化 + 结构化错误 | 5、11 | 已完成（早前批次） |
| 4 turn 持久状态机 + 审批在轮次存活 | 9、10 | **本批完成** |
| 5 会话事件库 | 12、13、14 | 已完成（上一批） |
| 6 前端对齐 | — | **本批完成** |

14 条判据全部有实现与独立观测点。

### 仍未做（明确留待后续）

- `_Turn` 仍是内存 dataclass：挂起期间「轮次打开」目前靠 `_approval_turn` 映射 +
  日志里的 `turn/suspended` 表达，**没有**把 turn 本体持久化到库；进程重启后
  靠 resume marker 与重启对账恢复，不是「turn 记录自己还在」。完整的持久 turn
  （含跨请求原子领取 next-step）是规格 §2.3 的更大工程，本批只做到「挂起不结束轮次
  并留下可判定的痕迹」。
- `pre-step` 决策点、`request-error` 监听器可 retry、工具级并发
  （`parallel`/`exclusive`）仍未做；`model/selection` 投影已在后续提交
  `797a778` 补上（记录完整选择、pending/落定、不进派生历史）。
- `session_inbox` 旧表仍未 DROP（阶段 2 的取舍）；投影全量重放未做增量折叠。
- `session_events` 与 `session_log_events` 两张表并存（分工见 §12 第 1 条）。
- 写者租约只在单进程内被 runner 与 HTTP 泵使用，多进程并发未实测。

## 17. 恢复分支与 main 的集成（0.1.97）

原会话的工作树在线上被回收后，宿主仓库的本地分支 `ade/sess_6919fb7f6a884494`
仍有最后一次提交 `797a778`（模型选择投影），它没有推到 GitHub。这次从宿主仓库
打 bundle 取回该提交，和 main 上的 0.1.96（goal 新轮驱动、退化 block、任务树）
合并：

- 保留 main 的 goal 新轮驱动：`_goal_round`/`_unfinished_todo_round` 不再回到
  内核，goal round 仍由 api.v1 在 `turn.end` 后以新 user turn 排入。
- 保留收件箱分支的插话排空：轮次收尾先 `_take_steering`，没有插话才结束；
  goal 续行排在插话之后。
- 收件箱写入改用事件化 `self.inbox.enqueue`，不再调用已移除的
  `SessionStore.enqueue_inbox`。
- 移动端隐藏全局「有 N 个工具调用等待确认」条，避免 iPhone 视口把 composer
  顶出可视区；「目标」按钮也在移动端隐藏。

集成后质量门：`pytest` 1075 passed / 1 skipped、ruff 通过、web tsc/vitest
257 passed/build 通过、Playwright 45 passed。

仍未做：`request-error` 监听器 retry、`pre-step` 决策点、持久 turn 本体、
工具级 `parallel`/`exclusive`、`session_inbox` DROP、投影增量折叠。

## 16. 与 main 的合并（阶段 4/6 之后）

本分支最后一步是把 `origin/main` 合进来（main 上已到 0.1.95，带来「未完成 todo
自动续行」与「真实窗口/压缩压力窗口拆分」两条线）。

**踩过的坑**：第一次合并误把分支自己的提交 `b2617cb` 当作合并基（真正的共同祖先
是 `c2d258c`）。后果是 `plugins/api_v1/portico_api_v1_inbox.py` 被判定成「main 删除
了这个文件」，整个阶段 2 的收件箱事件化眼看要被反向回滚。教训：**三方合并的 base
必须是 `git merge-base`**，用错会把「一方新增」误判成「另一方删除」。

重做后只剩一处冲突：`src/portico/kernel/pipeline.py` 的两段，都是两线在相邻位置
各自新增：

1. `_Turn` 字段——本分支的 `pending_claim`（插话领取号）与 main 的
   `unfinished_rounds`（未完成续行计数）都保留。
2. 轮次收尾分支——main 的「纯文字收尾但 todo 未完成 → 塞 system 提醒续行」与本分支
   的「收尾前排空插话」都保留，顺序定为**插话优先于续行**。理由：用户刚说的话必须
   先被处理；system 提醒只是「没有新输入时把模型拉回来」的兜底，排在后头才不会被
   续行循环饿死。

合并后完整质量门：`pytest` 1063 passed / 5 skipped（两侧用例同时通过，零回归）、
ruff 通过、`tsc --noEmit` 通过、`vitest` 31 文件 254 passed。

## 17. `model/selection` 投影（阶段 4 遗留项之一）

规格 §2.3 要求「模型选择投影：`model/selection` 记录完整选择但**不进模型历史**；
匹配的请求头清 `pending`，最近请求保留为 `lastUsed`」。本批补上。

**落点**：`write_context()` 写完 `turn.context` 之后紧接着写一条
`model/selection`（`status=pending`）；第一条模型事件真正到达时调用
`_settle_model_selection` 再写一条 `status=settled`。两处都在「这一轮已经开始
但还在 pending」的时间窗内，语义和 DSH 的请求头生命周期对得上。

**投影**（`portico_api_v1_log.project_model_selection`）：

- `lastUsed`：最近一次选择，含 `alias` / `provider` / `model` / `deployment` /
  `turn_id` / `log_seq`。别名与路由结果都要留——排查「这轮为什么换了模型」时
  缺任何一半都说不清。
- `pending`：还没落定的选择。落定事件只在 **alias 相同**时清 pending；落定的是
  另一个 alias 就不动它（否则并发/切换时会把别人的 pending 顺手清掉）。

**为什么不进历史**：`derive_messages()` 只认 `user/message`、`assistant/message`、
`tool/call`、`tool/result` 四类，`model/selection` 根本不在白名单里，所以它天然
被排除在模型历史之外。这条由 `test_selection_stays_out_of_model_history` 守着
——它描述的是「谁来回答」，不是模型看到的内容，混进去模型会以为自己说过这些话。

### 测试

`tests/plugins/api_v1/test_api_v1_model_selection.py` 9 例：投影在无事件时为空、
完整选择字段齐全、落定后 pending 清空且 lastUsed 指向最新、未落定则 pending 还在、
落定别的 alias 不清 pending、非 selection 事件不干扰投影、不进派生历史；
端到端两条——跑一轮后日志里确有 `model/selection` 且投影 `pending is None`、
会话消息仍然只有 user 与 assistant 两条。

变异对照五处全部转红：投影不区分 pending/settled（3 failed）、落定不看 alias
直接清 pending（1 failed）、投影不记路由结果（1 failed）、轮次不写
`model/selection`（1 failed）、回包后不落定（1 failed）。

### 仍未做

`model/selection` 的**轮次内每步固定同一路由**（对齐 `dsh-acp` 的路由快照绑定）
只做到了「记录」，没有做「强制」：现在每轮记一条选择，但工具循环后续各步若被
上层换成别的部署，日志会如实地记下来、不会拦。真正的快照绑定需要在管线里把
首步的路由结果钉进 `CanonicalRequest` 并在后续步骤复用，是独立的一项。

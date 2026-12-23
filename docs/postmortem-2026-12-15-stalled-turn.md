# 复盘：2026-12-14 线上会话「一直在思考、没有写代码」

> **2026-12-23 更新**：停滞看门狗已整体移除——不再注入 `[停滞提醒]`、不再按
> `finish_reason=stalled` 收尾，旧配置里的 `stall_reminder_rounds` /
> `stall_stop_rounds` 会被忽略。本文保留当时的设计与复盘记录。

> 对象：`sess_58e67f0495d64b8f`（标题《分析下当前项目 IOS 端退出网页后…为什么就会报会话中断？》）
> 数据：线上 `api_v1.db`（只读查询）+ 本次实现分支 `feat/detached-turns`
> 结论先行：**不是工具坏了，也不是模型没被批准；是「只读不写」的验证循环 + 没有单轮预算/停滞护栏 + 生成被 HTTP 连接绑死（iOS 挂起即取消）三者叠加，导致两次 40 分钟级的重复读代码，最后一次代码都没改。**

## 1. 事实：两次长轮各自做了什么

会话共 7 轮，前 5 轮是分析与方案讨论，真正「继续开发」发生在第 6、7 轮。

| 轮次 | 用户消息 | 时长 | 模型回合 | 工具调用 | 输入 token | 输出 / 推理 token | 结果 |
|---|---|---|---:|---:|---:|---:|---|
| 6 | `掉线时我自己配（0表示不设限制）` | 38.3 分钟 | 98 | 176（156 bash + 16 read + 4 todo/goal） | 4,433,201 | 377,321 / 360,607 | 被设备取消 |
| 7 | `继续` | 47.7 分钟 | 95 | 174（全部 bash） | 4,130,095 | 458,198 / 440,254 | 被设备取消 |

两次合计 **约 8.6M 输入 token**、**86 分钟**、**350 次工具调用**，`write` / `edit` 调用 **0 次**。
工具结果全部成功（436 个 exit 0，4 个 exit 1，2 个 exit 2），不存在「工具一直失败所以卡住」。

第 6 轮里模型自己写的计划（`todo_write`，round 18）：

1. **读完服务端/前端待改文件的精确代码**（`in_progress`）
2. 服务端：生成搬进后台 task（`pending`）
3. 服务端：detach 预算 / 对账 / 状态（`pending`）
4. 前端：visibilitychange / 同步流（`pending`）

到 round 92（74 个回合之后）它再次调用 `todo_write`，**第 1 项仍然是 `in_progress`，第 2 项起全是 `pending`**。
它在正文里写了「设计已经确定」「现在开始编辑」，紧接着又说「先读一遍要修改的具体代码段落」，然后继续 `sed -n` / `grep`——如此循环到被取消。
第 7 轮从「继续」重新开始，仍然只读不写。两轮合起来 350 次工具调用（bash 330 次、read 16 次）；全会话 468 次里 bash 442 次、read 22 次。424 条不同的 bash 命令里 281 条 `sed -n`、221 条 `grep`、47 条 `cat`、**0 条编辑**。

这不是「模型在思考一个很难的问题」，而是**把「动手前再确认一下」变成了无限循环**。

## 2. 根因链

### 2.1 直接原因：只读不写的验证循环

- 模型每轮都选择「再读一段代码」，而不是「现在改」；`todo_write` 的第 1 步永远做不完。
- 读的方式以 `bash` 为主（`sed -n` / `grep` / `cat`），`read` 工具全程只用了 22 次；命令几乎不重复（424 条里只有少量重复），所以现有的「重复工具调用提醒」不会触发。
- 它没有调用 `write`/`edit`，因此不存在「审批挡住写操作」；`bash` 是只读查询，也没有被挡。
- 更糟的是：提示词源码里本来有 per-tool 规则（`tool:bash` 明确写「不要用 cat/sed 打印整文件，切到 read 的 offset/limit」），但线上请求的 `system_blocks` 只有 7 段，**没有 `tool:*`**——`system_prompt.assemble()` 覆盖了 `build_prompt_plan()` 的工具段。模型实际没看到这条规则。

### 2.2 结构放大 1：没有单轮预算，也没有停滞护栏

- 线上 `agent.max_turn_input_tokens: 0`、`max_turn_cost: 0.0`，即**不限**。
- 现行循环是「模型只要还发工具调用就继续」，**没有回合/时长上限**；`create_goal(max_goal_rounds=40)` 的额度只约束「目标续行」（一轮结束后的下一轮），**不约束同一轮内的工具循环**，所以 40 轮额度对 98 个回合完全无效。
- 没有「连续 N 个回合没有任何写操作/没有状态推进就停」的看门狗；唯一的手段是用户手动点停止。第 6、7 轮都是这样结束的。

### 2.3 结构放大 2：生成被 HTTP 连接绑死，断了就从头再来

- 现行实现把整轮生成放在 `POST /chat/stream` 的响应体生成器里；Starlette 收到 `http.disconnect` 会取消响应任务，管线把这一轮记为 `cancelled` 并掐掉上游。
- iOS 切后台/锁屏是「页面被冻结 + TCP 被掐」的常态，于是 38 分钟那一轮被取消；用户发「继续」后，第 7 轮**从零重新读**，没有「上次读到哪、计划是什么」的检查点。
- 取消时只落了 `status=cancelled` 的助手/工具消息；**推理内容按设计不落库**（`_on_llm_completed` 注释「推理内容不落库——正文里已经有了」），而这两轮正文为空、只有工具调用，所以模型上一轮想清楚的方案在下一轮完全丢失。

### 2.4 结构放大 3：进度不可见，用户只能看到「思考」

- 轨迹事件（`turn.start/step.start/tool.*`）是**轮末批量落库**；生成期间前端只能看到流式正文/推理，看不到「第几回合、读了多少文件、改了 0 个文件」。
- 状态轮询只告诉前端 `running`，没有「这一轮已经跑了多少回合 / 多久 / 有没有产生写操作」。所以用户看到的就是「一直在思考」。
- 线上 `approval_mode: auto`：bash 全部自动放行，174 条只读命令无人被询问，也就没有「怎么一直在跑」的中途提示。

### 2.5 结构放大 4：事件按 token 落库，单会话把库撑到 1.8 GB

- 这个会话写了 **349,501 条 `session_events`**，其中 `reasoning.delta` 308,783 条；库文件 1.8 GB + WAL 1.2 GB。
- `reasoning.delta` 每个分片一行 SQLite，写放大明显；同时 `request.bound` 存了 257 份请求快照（约 62 MB）。
- 这不直接导致「不写代码」，但会让长会话的写入、备份、只读排查都变慢，也让「取消后恢复」更贵。

## 3. 它不是什么（排除项）

| 猜测 | 证据 | 结论 |
|---|---|---|
| 工具执行失败/审批卡住 | 468 次工具调用，436 次 exit 0；无 `tool.approval_required` 事件 | 排除 |
| 上下文超窗/压缩失败 | 每回合平均输入约 4.3 万 token，远低于窗口；无压缩报错 | 排除 |
| 模型只会说不会用工具 | 它成功调用了 bash/read/todo/goal；只是没调用写工具 | 排除 |
| 用户没给明确指令 | 用户明确说「继续」，且上一轮已确认 6 项落地清单 | 排除 |
| 服务端循环 bug | 每一轮工具结果都回了模型，回合正常推进 | 排除（但缺少止损） |

## 4. 与 DeepSeek Harness（DSH）对照

> DSH 事实取自本机安装包 `@deepseek-ai/dsh-*`（v0.3.0-rc.2）源码/README；ZPortico 取 `main` @ `101709a` 与本分支实现。

| 维度 | ZPortico（事故时） | DSH | 影响 |
|---|---|---|---|
| 一轮的执行位置 | 在 `POST /chat/stream` 响应体里；断连 = 取消 | 在 Host 进程的 `agent-loop` 里；RPC 只回 `accepted`，连接只是事件消费者 | DSH 切后台不会杀 turn；ZPortico 会 |
| 断线恢复 | 只能靠「一次性快照」`resume`，补不出 `done` | follow 基线 + tail page + `assistant/live-chunk`，可续上活流 | ZPortico 回前台必然报「连接中断」 |
| 步骤级进度 | 轨迹事件轮末批量落库；生成中只有正文/推理 | 持久 `turn/step` 事件 + 进程内 `assistant-stream`，UI 实时跟尾 | ZPortico 用户看不到「跑了 95 回合、改了 0 个文件」 |
| 未完成轮对账 | 无（崩溃后半轮永远缺 `turn.end`） | 打开会话时补 `interruptedTurnClosers`（`tool/result` + `step/end` + `turn/end{interrupted}`） | ZPortico 重启后无法区分「用户停的 / 崩的」 |
| 长循环护栏 | 无单轮预算（默认 0）、无停滞看门狗；只有 3/5/8 次重复调用提醒 | 同样没有单轮预算/停滞看门狗；有 3/5/8 重复提醒、compaction 0.8、工具结果 spill 12.5k | 两者都可能空转；DSH 靠断连不取消 + 对账 + 进度可见降低损失 |
| 系统提示词 | 源码有 per-tool 规则，但 `assemble()` 覆盖了 `build_prompt_plan()`，线上请求没有 `tool:*` 段；模型实际只看到「先读再改 / context 是预算」 | 明确写「Use the read tool — not shell commands like cat/sed/head/tail」并实际下发 | ZPortico 更容易滑向 bash 只读循环 |
| 目标轮次额度 | `max_goal_rounds=40`，只约束「一轮结束后的续行」 | `maxGoalRounds=256`，同样只约束 goal 轮 | 都不能阻止同一轮内 95 个工具回合 |
| 取消入口 | `/chat/stop`（显式） | `user/parent/hook/disposed` 显式原因；连接关闭不算 | 事故中两次都是设备取消，说明「断连即取消」仍是主路径 |

**一句话**：DSH 也会在「只读不写」上打转，但它把「生成」放在连接之外、把「步骤」持久化、把「中断轮」在下次打开时补齐；ZPortico 三件事都没做，所以同样的循环在 iOS 上直接变成「整轮被杀死 + 从头再来」。

### 4.1 本分支按 DSH 补齐的四件事

| DSH 机制 | ZPortico 对应实现 |
|---|---|
| `assistant/message` 内嵌 compact stream（`text-chunks`/`reasoning-chunks`/`tool-call-chunks`，`dt[] + texts[]/args[]`） | 每轮一条 `assistant.stream`，三类 delta 全部打包，`dt[]` 保留每个分片的毫秒间隔；实时 SSE 仍逐片下发 |
| `turn/step/tool` 边界事件按发生提交 | `_on_turn_event` 改为逐条 `append_event`，`/events` 生成中可见步骤 |
| `interruptedTurnClosers`：补 error tool result、`step/end`、`turn/end{interrupted}` | 启动对账补 `function_call_output`（已开始→结果未知；未开始→未开始）、`step.end`、`turn.end` |
| `session-auto-resume`：marker + 策略 + 续跑消息（不重放半截流/工具） | `agent.auto_resume=off/ask/resume`：对账后按策略排一条续跑 user 消息，由 runner 开新轮 |

## 5. 改进方案与计划

### P0（本分支已实现，对应线上用户已拍板的决策）

1. **生成与 HTTP 连接解耦**：每轮一个后台 `_pump` task；响应体只是读者。断连只 `detach` 读者，不取消生成；`/chat/stop` 仍是唯一取消入口。
2. **无读者时不缓冲**：读者队列为空时帧直接丢弃，只落盘；有读者但读得慢（积压 >1024 帧）就踢掉该读者，由同步流补齐，生成不背慢连接。
3. **掉线预算**：`/status` 暴露 `detached`；管线在每轮模型调用前通过 `turn_budget` 能力取掉线预算（`detached_max_turn_input_tokens` / `detached_max_turn_cost`，0 = 不额外限制），只收紧不放宽；读者回来即恢复全局预算。
4. **按轮重放起点**：`/status` 增加 `running_generation_id`、`running_turn_start_seq`；恢复时从该轮前一条订阅同步流，整轮重放（不依赖一次性快照）。
5. **前端生命周期**：`visibilitychange=hidden` 时主动 abort 本地 fetch 且不报错；回前台查 `/status`，running 就 reset + 从轮起点重放，已结束就刷新消息收尾。
6. **启动对账**：启动时扫「有 `turn.context`、没有 `turn.end`」的轮次，补 `turn.end{status=interrupted}` 与一条 `assistant(status=interrupted)`，让「服务重启丢的」和「用户停的」可区分。
7. **活流 resume**：生成还在跑时 `resume` 接回活流（回放 + 后续帧），不再是一次性快照；只有已结束且缓冲过期才回 `stream_expired`。
8. **per-tool guidance 回到请求**：`system_prompt` 注册表装配后，把 `build_prompt_plan()` 的 `tool:*` 段补回并按 order 排序；线上请求从 7 段变为包含各工具规则，`tool:bash` 的「不要 cat/sed 打整文件」真正生效。

### P1（停滞看门狗已实现；其余建议本迭代内做）

1. ~~**停滞看门狗（真正解决「空转」）**~~ ✅ **已实现（2026-12-15）**：连续 12 个工具回合没有「写文件 / todo 真正变化 / 新建文件」就注入 `[停滞提醒]`；再连续 12 个回合无进展，按 `finish_reason=stalled` 收尾并输出进度报告（`stall_reminder_rounds` / `stall_stop_rounds`，0 = 关闭/只提醒）。写文件、`git_commit`、todo 指纹变化、bash 写命令都会清零计数；原地重写 todo 不算推进。
2. ~~**把「只读」变成可见指标**~~ ✅ **已实现**：管线每轮发 `turn.progress`（不落库，避免加剧事件膨胀），`/status.progress` 暴露 `round/tool_calls/written_files/created_files/stall_rounds/elapsed_ms`；前端顶部实时显示「第 n 回合 · 工具 m 次 · 已改 x 个文件 · 连续无进展 k 回合」。
3. ~~**步骤事件实时落库**~~ ✅ **已实现**：`turn.start/step.start/tool.call/tool.result` 改为逐条落库，生成中 `/events` 就能看到步骤；token 分片走 compact，不再一 token 一行。
4. ~~**系统提示词补两条硬规则**~~ ✅ **已随 P0 下发**：`tool:bash` 的「不要用 cat/sed/head/tail 打印整文件」与 `tool:read` 的「同一文件不要反复整读」已经进入实际请求。
5. ~~**事件保留策略**~~ ✅ **已实现无损 compact-on-write（对齐 DSH）**：每轮模型尝试把 `text.delta`/`reasoning.delta`/`tool_call.delta` 打包成一条 `assistant.stream`，记录 `dt[] + texts[]/args[]`，原始分片边界与时间间隔都可展开；实时 SSE 仍逐片下发。旧库用 `scripts/compact-session-events.py` 迁移（`--backup --vacuum`），迁移后旧 delta 行删除、文件空间回收。
6. ~~**bash heredoc / 脚本写文件无法识别**~~ ✅ **已识别（2026-12-15）**：bash 执行前后各拍一次工作区快照（size/mtime），diff 出修改/新增/删除并写进 `meta`；写文件、新建文件都会计入停滞看门狗的「进度」，命令文本启发式只作为快照不可用时的兜底。提示词也明确要求「不要用重定向/heredoc 改工作区文件，改用 write/edit」。真正「禁止」写入需要 overlayfs/文件审计，未做。

### P2（后续）

1. ~~**持久化 job**~~ ✅ **已实现 turn 级自动续跑（对齐 DSH 的 session-auto-resume 全量）**：`session_auto_resume` marker（turn.start 写入 / turn.end 删除）、`settled` 标志（区分普通重启与崩溃循环）、`off | ask | resume` 策略、`unsettled` 策略、恢复卡（`GET/POST /auto-resume` + Web 卡片）、`auto_resume_concurrency` 并发限制、每次重启的报告持久化。恢复方式是补工具 error result + 关轮 + 排一条新 user 消息开新轮；**不重放半截流、不重放已执行工具**。
2. **跨端恢复**：iOS 原生客户端复用 `/status` + 同步流 + `running_turn_start_seq`，不再各自实现一套。
3. **成本可视化**：`/status` 带当前轮已花 token/费用，掉线时在通知里提示「后台仍在跑，按掉线预算」。

## 6. 验收标准（本分支）

- 客户端断开后：上游不被取消、助手消息最终为 `completed`；`/status` 在断连期间 `running=true, detached=true`，带 `running_generation_id` 与 `running_turn_start_seq`。
- 生成中 `resume` 能接回活流并收到 `done`；已结束且缓冲过期仍返回 `stream_expired`（且 `retryable` 语义正确）。
- 掉线且配置了 `detached_max_turn_input_tokens>0` 时：在这轮的回合边界按掉线预算停下，报告里出现「掉线预算」；恢复连接后下一轮回到全局预算。
- 进程重启前有 `turn.context` 无 `turn.end` 的轮：重启后出现 `assistant(status=interrupted)` 与 `turn.end{status=interrupted}`。
- 前端：`hidden` 不产生 `stream_interrupted` 红条；`visible` 且服务端 running 时从轮起点重放；结束/取消后消息收尾。
- 请求留痕的 `system_blocks` 里出现 `tool:*`（至少 `tool:bash`），包含「不要用 cat/sed 打印整文件」规则。
- 连续 12 个工具回合无「写文件 / todo 推进 / 新建文件」→ 下一次模型请求出现 `[停滞提醒]`；再连续 12 个回合无进展 → `finish_reason=stalled`，助手报告含回合数、文件数、最后几步与 todo；写文件或 todo 真正变化会清零。
- bash 用 heredoc 新建/修改文件时，工具结果 `meta.created_files/changed_files` 能识别，并计入进度（不依赖命令文本）。
- 生成中 `/status.progress` 有 `round/tool_calls/written_files/stall_rounds`，前端顶部实时显示；事件流保留推理审计（按轮合并），step 边界逐条落库。
- 生成中 `GET /events` 已能看到 `turn.start/step.start`（不再等轮末）。
- 每轮只落一条 `assistant.stream`，`text/reasoning/tool_call` 三类 delta 都带 `dt[] + texts[]/args[]`，`expand_stream_records` 能还原每个原始分片与时间。
- 重启后：悬空工具调用补 `function_call_output`（已开始→结果未知、未开始→未开始），并有 `step.end`/`turn.end{interrupted}`；`auto_resume=resume` 时自动排一条续跑消息开新轮。
- 重启恢复卡：marker 残留时 `GET /auto-resume` 列出会话；`ask` 下 `POST /auto-resume/decide` 才会续跑；`resume` 直接排队；`settled=0`（崩溃循环）时走 `auto_resume_unsettled`。
- 全量 `pytest`、`ruff`、`tsc`、`vitest`、`build` 通过；Playwright 按 AGENTS.md 跑（无浏览器则注明未跑）。

## 7. 本次实现的边界与遗留

- 掉线不设 TTL 是用户明确选择；停滞看门狗（已于 2026-12-23 移除，见文首）当时会在连续 24 个无进展回合（第 12 回合先提醒）后停下，但**这 24 个回合本身仍会消耗 token**。
- 进程崩溃仍会丢内存中的轮次与半截流；现在做的是 **turn 级**自动续跑：补工具 error result、关轮、再排一条续跑消息，不重放已执行的工具。真正的「从第 N 步精确续跑」仍需持久化 job + 工具幂等，未做。
- 慢读者会被踢掉（>1024 帧积压），需要靠同步流补齐；这是用「不阻塞生成」换「极端慢网可能丢一段 POST 流」。
- 新写入已按**无损 compact** 落库；已有 1.8 GB 需要一次性迁移：
  `PYTHONPATH=src .venv/bin/python scripts/compact-session-events.py --db <api_v1.db> --backup --vacuum`。
  迁移会删旧 delta 行并替换为 `assistant.stream`；先停服务、先 dry-run。

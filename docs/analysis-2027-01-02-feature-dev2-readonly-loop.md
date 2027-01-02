# 分析：线上《特性开发2》为什么七小时没写一行代码，却一直在调工具

> 对象：`sess_ff3c67d60ffa4360`（《特性开发2》，`volcengine/deepseek-v4-1-flash-261017`，
> 工作区 `/workspaces/zos/.ade/worktrees/sess_ff3c67d60ffa4360`），线上版本 **0.1.158**。
> 数据源：`ali_hy:/opt/zportico/data/api_v1.db`（`session_events` / `messages` /
> `context_checkpoints`）、`journalctl -u zportico`、宿主上的 worktree。
> 采样时刻：2027-01-02 14:44（北京时间），第三轮仍在跑。

## 0. 一句话结论

**它不是卡住了，也不是写失败——是七小时里一次 `write`/`edit` 都没发起过**：
680 次工具调用里有 671 次是 `bash`/`read`（604 + 67），源码树 `git status` 干净（只有 `.tmp/` 草稿）。
之所以走不到「写」，是因为**每 5–7 分钟就被压缩重开一次**：压缩把前缀换成一份 5k 字
「事实清单 + 下一步」，代码原文全丢；模型要改汇编必须把同样 4 个文件重读一遍；
重读又把上下文顶回压力线——「读 → 压 → 重读」的空转。

三个独立的坏消息叠在一起：**压缩落库从来没成功过（0 条 checkpoint）**、
**估算比真实 prompt 高 1.3–2.3 倍（中位 1.7）**（实际 5 万真实 token 就压）、
**300 轮预算在它刚说「现在开始落地」2 秒后到线**。

## 1. 现场数据

### 1.1 三轮，两个收口，零产物

| 轮 | 起 → 止（北京） | 回合 | 收口 | 费用 | 说明 |
|---|---|---:|---|---:|---|
| 1 | 11:59:28 → 12:38:01 | 169 | `tool_calls` + `suspended` | ¥3.69 | 末尾 `ask_user` 问 S3.3 落地范围 |
| 2 | 13:05:45 → 14:12:58 | 300 | **`budget`**（单轮上限 300） | ¥6.14 | 满轮被截，2 秒前刚说「现在开始落地」 |
| 3 | 14:36:57 → 仍在下 | 41+ | — | ~¥0.9 | 用户回「继续」后自动起的新一轮 |

合计 ≈ **¥10.7**，`git status --short` 只有 `?? .tmp/`，`git log` 最新一条还是上一片 S3.2 的合并。

### 1.2 工具画像：680 次调用，0 次写

| 工具 | 次数 | 备注 |
|---|---:|---|
| `bash` | 604 | 绝大多数是 `cat`/`sed -n`/`grep`/`ls`/`git`；只有 6 次写到了文件，且全是草稿（`.tmp/arch.txt`、`.tmp/ctx_doc.txt`、`.tmp/baseline_check.log`） |
| `read` | 67 | 集中在 4 个核心文件（见 1.3） |
| `todo_write` | 2 | 都在第 1 轮 114/121 回合，之后再没更新过 |
| `job_start`/`job_output` | 1/3 | 跑基线 `construct/check.sh` |
| `glob`/`ask_user` | 1/2 | 其中 1 次 `ask_user` 是同一调用的续接回放 |
| `write`/`edit`/`apply_patch`/`present`/`git_*` | **0** | —— |

模型不是被权限拦住的（`approval_mode: auto`，`write`/`edit`/`apply_patch` 都在请求的
tool 列表里，`requires_approval: true`），是**从来没试过**。

### 1.3 指纹：每次压缩完，先重读同样 4 个文件

`read` 工具的调用序列（时间 → 文件）几乎就是压缩时间表的镜像：

| 压缩发生 | 之后立刻重读 |
|---|---|
| 12:04:51 | 12:04:56 `task_context.h`+`arch_macro.h`、12:04:58 `schedule.S`、12:04:59 `trap_entry.S` |
| 12:10:36 | 12:10:48 同四件 |
| 12:14:54 | 12:14:55 `task_context.h`、12:15:12 `schedule.S`+`trap_entry.S`、12:15:28 `arch_macro.h` |
| 12:37:02 | 12:37:04 同四件 |
| 13:32:23 | 13:32:40 `schedule.S`+`trap_entry.S`、13:32:42 `arch_macro.h`、13:32:55 `task.c` |
| 13:44:29 | 13:44:30/34/39/42 同四件 |
| 13:54:11 | 13:54:16 `task_context.h`+`arch_macro.h` |
| 14:36:56（新一轮起手） | 14:37:00 `task_context.h`、14:37:02 `schedule.S`、14:37:03 `arch_macro.h`、14:37:17 `trap_entry.S` |

累计：`task_context.h` 9 次、`arch_macro.h` 8 次、`schedule.S` 8 次、`trap_entry.S` 7 次
（还不算 `bash cat` 的那些；`schedule.S` 在全部命令里出现 20 次）。

## 2. 直接原因：每 5–7 分钟被「重开」一次

### 2.1 22 次压缩，全部发生在真实 prompt 只有 4–6.6 万 token 时

| 指标 | 实测 |
|---|---|
| 压缩次数 | 22 次（第 1 轮 7、第 2 轮 13、第 3 轮 2） |
| 触发时的**估算** token | 82,435 – 93,837（压力线 `min(D=85,000, 0.75×131,072=98,304)`） |
| 同一周期**真实** prompt 峰值 | 36,545 – 66,013（中位 ≈ 48k） |
| 每次裁掉 | 55 – 1282 条消息，只留 8–29 条 |
| 单次耗时 | 14–20 秒；**换轮的那次 185 秒** |
| 摘要 | 18 次有（4.6k–5.9k 字），**4 次没有**（结构校验失败 → 只裁剪） |

也就是说：名义窗口 131,072，**实际在 ~5 万真实 token 就压**，可用工作记忆只剩
「一份摘要 + 最近 8 条」。

### 2.2 摘要里没有代码，只有「事实 + 下一步」

checkpoint 正文（14:36 那次，13,091 字）长这样：

```
<facts>
goal: 继续 待办：S3.3 影响分析与测试用例设计…；宿主 gtest：双帧布局 + tag 访问器契约（红）…
constraint: Frame kind lives in the low 4 bits of ctx->sp…
file: schedule.S switch_to pushes 128 B in two 16*REGBYTES steps…
next_step: S3.3 影响分析与测试用例设计（帧布局/tag/双帧切换路径）
```

`next_step` 在 14:04 那次是「Produce the S3.3 impact analysis + TDD case design…」，
到 14:36 还是同一句——**计划指针几小时没前进过一格**。要改 `schedule.S` 的
`save_callee_reg` 偏移，必须看原文；摘要不给原文，于是只能重读，重读又触发下一次压缩。

### 2.3 四次压缩连摘要都没有

`压缩摘要结构无效（chars=…），回退裁剪` 在 13:06、13:49、14:10、14:43 各出现一次，
对应事件的 `summary_chars: 0`。其中 13:06 那次是第 2 轮的起手压缩：
**224,729 估算 token / 489 条消息一次性烧掉，不给摘要**。之后模型只能把设计文档
重新抠成文本再读（`.tmp/arch.txt` 746 行、`.tmp/ctx_doc.txt` 487 行就是这么来的）。

## 3. 三个放大器

### 3.1 压缩结果从来没落库（本轮最该修的一条）

- `context_checkpoints` 在这台机器上**只有 2 行**，都是《特性开发1》12-31 的 legacy/reset 遗留；
  本会话 22 次压缩 = **0 行**。
- 22 条 `context.compacted` 事件里没有一条带 `surface` 字段（kernel 只在
  `result.layers["surface"]` 存在时才写，即提交成功），**说明提交一次都没成功**。
- 日志里只见到 2 次显式失败（`facts 证据校验失败…f-001: goal 引文与被引消息不重合`），
  其余十几次是**静默 return**：`portico_context_compaction.py:1618`（无摘要不落库）、
  `:1637`（取不到 `objective_seq` 直接 return，连日志都没有）。

后果有两层：

1. **anchored 校准永久失效**（`:764`：没有 surface 时 `max(observed, before_est)`，
   即永远采信偏高的估算）→ 估算高 1.3–2.3 倍这件事永远纠不回来 → 持续过度压缩；
2. **每个新 turn 都要把整段历史重压一遍**：14:36:56 那次是
   `572,352 → 20,815` 估算 token、裁 1,282 条、耗时 185 秒。压完从第 1 步重来。

### 3.2 计划状态只在上下文里，压缩一冲就没

`todo_write` 只调过 2 次（第 1 轮 114/121 回合，内容是同一份 11 项清单），此后
**一次都没更新**；第 2 轮收口报告里还印着 `Current todos (0/11 completed)`。
所以压缩器只能拿摘要模型自述的 `next_step` 当指针，而它每次都复述第 1 项。
真正能扛住压缩的「进度账本」（todo 表）从来没被写进去。

### 3.3 收口时机每次都卡在「刚要动手」

第 2 轮最后两条正文（14:12:56）是：

> S3.3 的契约我已经对齐到 arch §7…下一步先落宿主红用例（帧尺寸/偏移/访问器），再改 `task_context.h`。
> **现在开始落地。先把影响分析与用例设计写成文档，再写红用例。**

2 秒后 `turn.end{finish_reason: budget, rounds: 300}`。用户回「继续」→ 新一轮先花
185 秒把 57 万 token 压成 2 万 → 模型从「读同样 4 个文件」重新开始（14:37 的读序列）。

### 3.4 范围本身也超纲

第 1 轮末尾 `ask_user` 给了三个选项，用户选了**最大**的那个：
「完整按 arch §7 落地（含独立调度栈、outer/nested 双入口、trampoline、ctx 实体），
一次做完 S3.3 + S3.4 前置」。这是 4 个核心文件 + 板上用例的 ABI 级改造，
本来就不可能塞进 5 分钟一个窗口里；而模型又坚持「先把耦合面全摸清再动手」，
于是每次都回到「摸清耦合面」这一步。

## 4. 根因（按层）

| 层 | 缺陷 | 位置（0.1.158） |
|---|---|---|
| 压缩-落库 | 无摘要/无 objective_seq 时静默 return；facts 校验整批失败即放弃；摘要结构无效直接退化成「只裁剪无摘要」 | `plugins/context_compaction/portico_context_compaction.py:1618`、`:1637`、`:1652`、`:1697`、`:477` |
| 压缩-校准 | anchored 校准依赖 surface，而 surface 永远为空 → 估算按 GLM 标定的系数（`_CJK_TOKENS_PER_CHAR=0.6`）对本模型高估 1.3–2.3 倍（中位 1.7），且无法自纠 | `:732-772`、`src/portico/kernel/compaction.py:114,128` |
| 压缩-阈值 | `min(D=85k, 0.75×131,072)` 在**真实** 5 万 token 就触发；换轮时不复用上一代 checkpoint，整段重压 | `:1008-1011`、`plugins/api_v1/portico_api_v1_store.py:1805` |
| 行为 | 只取证不产出；11 项 todo 从不更新；压缩抖动提醒每轮只触发一次且只是文本（第 2 轮压了 13 次，提醒最多 1 次；nudge 不落库，这条按代码读，未从数据直接确认） | `src/portico/kernel/pipeline.py:_stall_nudge` |
| 收口 | 300 轮/轮，按轮数而不是按产物收口；到线后没有「本轮产物清单」以外的抓手 | `config/portico.yaml:24` |

## 5. 修法

### P0 止血（压缩，改完这版才谈别的）

1. **落库不许静默**：`not summary`、`not objective_seq`、`cutoff is None` 三处都要打日志；
   无摘要时用 `facts + next_step` 合成最小 checkpoint 照常落库；`objective_seq` 缺失时
   退回首条 user 消息的 seq（`anchor_seqs` 已经能给，只是被裁没了）。
2. **facts 校验改成逐条丢弃**（丢坏的那条，留下其余），而不是整批 `return`；
   线上 `f-001: goal 引文与被引消息不重合` 反复出现，说明 goal 事实的取文方式本身不可靠，
   应该从 goal 表结构化取，而不是让摘要模型引用原文。
3. **摘要结构无效要重试一次**（换 prompt / 放宽必填段），不要退化成「只裁剪无摘要」；
   退化了也要把上一版 checkpoint 原样带上，别把 6 小时历史一次烧光。
4. **恢复 anchored 校准**：surface 修好后先用真实 `input_tokens` 标一次系数
   （本模型实测 est/real 中位约 1.7，不是 1.0）。

### P1 行为（让它先落盘再取证）

5. 压缩抖动提醒**可重复触发**，第 2 次起改成硬约束：本轮没有任何 `write`/`edit` 时，
   先要求写「当前结论 + 下一步」到文件（哪怕 20 行），才允许继续读。
6. 压缩摘要的 `next_step` **从 todo 表生成**（第一个 in_progress/pending），不再采信摘要自述；
   压缩后把 todo 列表原样重注入。
7. 收口按产物：`budget` 报告里区分「有产物/只有取证」，并对「连续 N 轮无写」单独计数
   （现在 `no_progress_nudge_rounds: 6` 只看重复读，读新东西就清零，这个会话里从没触发过）。

### P2 配置与用法

8. 该模型 `compaction_window: 131072` 与 1M 上下文严重不匹配（DSH 的触发点按
   589k 对齐过，见 `config/models.yaml` 注释）。P0 修好后建议回到 262,144
   （≈110k 真实 token 才压），或至少别再叠加 1.8 倍高估。
9. 会话用法：ABI 级切片不要「一次做完」。给显式窄目标（例如「只改
   `task_context.h` + 加一条宿主 gtest 红用例，两个文件，做完停下」），
   或换更强的模型跑 S3.3。

## 6. 验收用例

| 层 | 用例 | 期望 |
|---|---|---|
| compaction | 摘要结构无效 | 重试一次；仍失败则沿用上一版 checkpoint，`summary_chars>0` |
| compaction | facts 证据校验部分失败 | 只丢坏 fact，`surface` 正常提交 |
| compaction | 无 objective_seq（首条 user 已被裁） | 用 `last_user_seq` 兜底并落库，日志有记录 |
| compaction | 连续 5 次压缩 | `context_checkpoints` 至少 1 行，且第 2 次起 `trigger_tokens` 用 anchored 校准值 |
| api_v1 | 新 turn 起手 | 复用上一代 checkpoint，不再出现 `572,352 → 20,815` 这种全量重压 |
| kernel | 同一轮压缩 ≥6 次且 0 次 write | 第二次提醒升级为「先落盘再继续」 |
| kernel | 300 轮到线 | 报告区分「有产物/只有取证」，`tool_calls>0 write=0` 时明确写「本轮没有产出文件」 |

## 7. 待确认

- `facts` 证据校验失败的 `f-001` 是 goal 事实，本会话 14:33 才有 goal；12:04 起的
  静默失败更可能是 `objective_seq` 或 `cutoff` 分支，需要加日志后在线上复现一次确认。
- 估算 1.8 倍的偏差里有多少来自 `tool_result_pruner`（>8192 字裁头尾）与
  `estimate_text_tokens` 的系数，需要拿一次真实请求的 item 级估算对照 provider usage 拆开。

# 单轮提醒与单轮预算：不猜「有没有进展」

> 对应代码：`src/portico/kernel/pipeline.py` 的 `_stall_nudge` / `_budget_gate`，
> 配置在 `AgentConfig.no_progress_*` 与 `max_turn_input_tokens` / `max_turn_cost`。
> 起因：`sess_a6156a5ecc34474e`（rsim，40 轮）被旧熔断误收口。

## 1. DSH 怎么做

- **不判进展**。`dsh-agent-loop` 的 Known Limitations 写着 *No built-in turn budget*：
  工具调用或 steering 会让当前轮次继续，限制失控轮次的策略必须由宿主在
  `agent/turn-stopping` 这类生命周期扩展点上自己取消。DSH 自己从不判断「这一轮算不算有进展」。
- **退化成环只提醒**。`dsh-repeat-tool-reminder` 对**完全相同**的工具调用在 3/5/8 次各发
  一条提醒，只提醒、从不阻断。
- **硬边界只用数字**。goal 的 `maxGoalRounds`、工具超时、压缩由 token 压力触发；
  这些都能说清「是哪条上限到了」。
- **可观测**。session log、token meter、timeline 把过程摊开，停不停由人决定。

## 2. 为什么 Portico 不再判「进展」

旧判据：一轮里有正文 / 改文件 / 动 todo·goal 才算进展，连续 20 轮催办、40 轮收口。

线上反例 `sess_a6156a5ecc34474e`（2026-12-27，`req_a8fdafe47e40427d`）：40 轮、73 次工具调用，
**73 个取证指纹全不相同**（`mcp/server.py`、`crates/server/src/api.rs`、
`crates/kernel/src/kernel_host/project.rs`… 每个文件、每段行号都是第一次读），上下文从
7 条 item 单调长到 179 条、输入 token 12k→48k、**0 次压缩**。它只是在两个新需求上先取证，
却被判成空转直接收口。

而真正病态的 `sess_ebc226ac28b04bac`（342 轮、26 次压缩、16M 输入 token、0 行改动）每一轮
命令都不一样，旧判据在 40 轮时也没救回来。**判「进展」这件事在工具形状上做不到。**

## 3. 现在的分工

### 3.1 只提醒（每类每 turn 一次，绝不收口）

| 提醒 | 触发 | 依据 |
|---|---|---|
| 打转 | 连续 `no_progress_nudge_rounds`（默认 6）轮读的都是已读内容、没改文件、没写正文 | 取证指纹 + 已读区间 |
| 压缩抖动 | 一轮里压缩达到 `no_progress_compaction_rounds`（默认 6）次 | `turn.compactions` |
| 只读长跑 | 连续 `no_progress_silence_rounds`（默认 20）轮没有可见正文、也没动过文件 | 静默轮数 |

「读到的都是读过的」判的是**同一份内容**，不是同一个参数：

- `read`：`[offset, offset+limit)` 被已读区间的并集覆盖才算重复（读过 0-100 再读 0-50 算重复，
  读 0-150 算新信息）；
- 其它工具：`工具名 + 归一化参数 + 返回内容摘要（blake2b 8 字节）`都一样才算重复——参数一样
  但内容变了（文件被改）算新信息；
- 压缩之后清空这两张表：压缩把原文换成摘要，重读本来就该算新信息。

### 3.2 硬边界：只有数字

- `max_turn_input_tokens`（默认 **22M**）与 `max_turn_cost`（默认 0=不限）；
  到线时 `finish_reason=budget`，账单写清「到哪条上限、花了多少、怎么继续」。
  默认 22M 取线上 202 个 turn 的 p95（p50 1.6M / p90 13.9M / p99 34.8M）。
- `max_turn_rounds`（默认 0=不限，建议长跑项目设 **300**）：按「跑了几轮」收口。
  token 预算管不到「上下文不长但回合很多」的长跑——线上 `sess_af504f650fd04a21`
  一轮 370 回合、28 分钟，输入 token 从未越线，退化（动作复读）却出现在第 ~340 回合。
  到上限的 80% 先提醒一次「先落盘」，到线同样走 `finish_reason=budget` 的暂停账单
  （payload 里 `reason=rounds`），不是失败。
- 用户随时可以点停止；状态条实时显示「第 n 回合 · 工具 m 次 · 已改 x 文件 · 压缩 k 次 ·
  输入 t token」。

停下来的理由只有这两种：**你设的数到了**，或者**你按了停止**。没有第三种。

## 4. 仍然不确定的部分（故意 fail-open）

- 命令参数差异算不同调用：`grep X` 与 `grep X | head`、相邻 `sed` 窗口都算新信息；
- 输出里带时间戳/PID/耗时时，同一条命令会被一直算成新信息；
- 工具输出被截断时，摘要只覆盖截断后进上下文的那部分；
- 不同文件里内容完全相同不算重复（没有跨目标去重）。

偏差方向一律是「宁可少提醒，也不误伤取证」。真正的硬兜底是预算，不是启发式。

## 5. 后续（不在本次范围）

- 压缩保热数据 + 摘要里带「已拍板的设计决策」+ 超大工具输出先裁剪——这才是 342 轮那种
  压缩抖动的解药（本次只把抖动变成可见的提醒）。
- `edit` 放宽对精确原文的依赖（行区间 + 内容校验或 apply_patch 式上下文），从源头减少
  「压缩后必须重读」。

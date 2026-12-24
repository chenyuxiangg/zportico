# Token 成本治理

一次「看起来很简单」的开发请求，账单可能主要不是模型单价造成的，而是**同一段上下文被反复发送**。
这份文档记录四个开关与一条纪律，以及它们各自的代价。

## 先看钱花在哪

一次工具循环里的每一轮模型调用都会把**整段历史**重新发一遍。于是：

```
一次 turn 的费用 ≈ 轮数 × 每轮上下文 tokens × 单价
```

三个乘数里，轮数由 agent 决定，上下文大小由压缩策略决定，单价由厂商/缓存命中决定。
真正容易被忽略的是**缓存命中率**：

| 场景 | 输入单价（DeepSeek V4.1 Flash，闲时） | 30M 输入 tokens 的费用 |
| --- | --- | --- |
| 前缀稳定，命中缓存 | ¥0.02 / 1M | ≈ ¥0.6 |
| 前缀被改写，缓存未命中 | ¥1.00 / 1M | ≈ ¥30 |

所以「压缩」不是越勤越好：每压一次，prompt 前缀就变一次，厂商的提示缓存从头建立。
压缩要**一次压到位、之后复用**，而不是每轮重算。

## 1. 每个模型都能配上下文窗口

窗口决定压缩什么时候触发。查不到窗口时内核按 128K 兜底，这个值对大多数新模型都偏小，
会导致压缩触发得过早、过勤。

两个配置入口（优先级从高到低）：

```yaml
# models.yaml
models:
  smart:
    - provider: volcengine
      model: deepseek-v4-1-flash-261017
      priority: 1
      # ① 按部署配：只影响这一个别名里的这一条部署
      caps: { context_window: 262144 }

# ② 按型号配：同一个 provider/model 的所有别名、以及直连 provider/model 都生效
context_windows:
  volcengine/deepseek-v4-1-flash-261017: 262144
  # 也支持去掉快照后缀的写法（-261017 / -1017 / -20241022 会被忽略）
  # volcengine/deepseek-v4-1-flash: 262144
```

窗口解析顺序：

1. 部署上的 `caps.context_window`
2. `models.yaml` 顶层的 `context_windows[provider/model]`（含去掉快照后缀的匹配）
3. 动态模型目录（厂商 `/models` + LiteLLM 型号表，支持快照后缀归一化）
4. `plugins.context.compaction.config.fallback_context_window`（默认 128000）

窗口不决定能塞多少，只决定**什么时候开始压**。设得越大，每轮携带的上下文越多（缓存命中时便宜，
未命中时很贵）；设得越小，压缩越频繁。按自己的缓存命中率来选，不要盲目填模型上限。

## 2. 压缩：一个 turn 只压一次，前缀保持稳定

`plugins.context.compaction` 的配置：

```yaml
plugins:
  context.compaction:
    config:
      pressure_ratio: 0.75      # 超过窗口 75% 触发压缩
      target_ratio: 0.6         # 压到窗口的 60%（必须低于 pressure_ratio）
      recompact_ratio: 0.95     # 同一个 turn 里，只有超过 95% 才允许再压一次
      keep_recent_items: 8
      summarize: true
```

行为：

- 同一个 turn 里第一次超过 `pressure_ratio` 时压缩一次，压到 `target_ratio`，
  并把结果记在 turn 上；
- 之后每轮把上一次的结果传给插件（`previous`），**低于 `recompact_ratio` 就原样复用**，
  prompt 前缀不再变化，提示缓存继续命中；
- 上游报上下文溢出时仍然立即压（`context-overflow` 不看 `previous`），先保证请求能发出去。

为什么要有 `target_ratio`：如果压完还停在 `pressure_ratio` 之上，下一轮立刻再次触发，
等于每轮都重写 prompt 前缀——缓存全部失效。压缩必须一次压出足够的余量。

代价：压缩后的 checkpoint 在一段时间内不会更新，极旧的信息只能靠摘要。
`target_ratio` 越低、`recompact_ratio` 越低，压缩越勤（信息更新鲜，但更贵）。

压缩摘要本身也是一次模型调用，会以 `request_id=<主请求>:compaction` 记进 usage_events，
不会变成「账单里有、用量页没有」的隐形开销。

## 3. 单轮预算：超了就停下来把账讲清楚

`portico.yaml` 的 `agent` 段（设置页「沙箱与 agent」可改，立即生效）：

```yaml
agent:
  # 没有轮次硬上限；用单轮预算兜底
  max_turn_input_tokens: 2000000 # 单轮输入 token 预算；0 = 不限制
  max_turn_cost: 2.0             # 单轮费用预算（元；币种跟价目表 currency）；0 = 不限制
```

检查点在一轮「模型 + 工具」都结束之后，所以已经做完的改动不会白费。
超限时这一轮以 `finish_reason=budget` 结束，并输出一份报告，包含：

- 花了多少：轮数、耗时、输入/输出 token、缓存命中、费用；
- 改了什么：本轮 write/edit/present 过的文件、最后几步工具调用、未完成待办；
- 继续的代价：平均每轮 token/费用，按这个节奏再跑 20 轮的估算；
- 选项：`继续`（新一轮重新计预算）、`先收尾`、`换模型 <别名>`、去设置里放宽上限。

预算算不出费用（模型没配价目表）时只按 token 预算停，并在报告里说明原因。

### 提前收工：用 goal round 续行（对齐 DSH）

长任务里模型经常「叙述完下一步就 stop」。这类续行交给 goal，而不是靠猜 todo：

- 会话里有一个 `phase=active` 且**已授权**（armed）的 goal 时，模型 stop 后管线会追加
  一条 `user` 角色的 `<goal_round>` 指令（目标 + Round n/max），继续同一 turn；
- goal 的 `max_goal_rounds` 默认 0 = 不设固定轮次上限；显式正数是可选硬上限，
  用满后写 `round-limit` blocker；
- 上游因输出长度截断（`finish_reason=length`）会停用续行，不硬续；
- 模型自己报 blocked 需要同一理由连续 `blocked_after_rounds`（默认 3）轮，否则被拒绝；
- 续行权限是**进程本地**的：插件重载/进程重启后全部 disarmed，必须由人重新
  resume（网页上的「恢复续行」或 `POST /sessions/{id}/goal {"action":"resume"}`）；
- 用户中断正在进行的 goal round 会把 goal 置为 paused。

goal 通过 `create_goal` 创建（只允许在用户直接发起的轮次里），用
`get_goal` / `update_goal(id, revision, action)` 维护；渲染进 system prompt 的
`## Current goal` 会带 id、revision、phase、轮次与 armed 状态。

## 4. 定价与币种：让界面显示 ¥

> 价目表的来源、公式、缺价兜底与改价规则见 `docs/usage-cost-plan.md`。

**开箱即用**：内置价目表 `src/portico/kernel/pricing_book.yaml` 已经按国内厂商的
人民币挂牌价配好（版本 `2026-12-23`），随 wheel 一起发布；不写任何配置也能算出
`¥` 账单。三层覆盖，后层按字段合并、只改你写的那几项：

```
src/portico/kernel/pricing_book.yaml   ← 内置（改价要发版）
budgets.yaml 的 pricing: 段            ← 这份部署的调价
plugins.meter.sqlite.config.pricing    ← 单点覆盖 / 试验
```

`plugins.meter.sqlite.config` 只需要写例外：

```yaml
plugins:
  meter.sqlite:
    config:
      currency: CNY          # 价格与 cost 字段的币种：USD / CNY（默认跟价目表，CNY）
      pricing_book: /opt/zportico/pricing.yaml   # 换一份价目表（离线/内网部署才需要）
      price_version: "2026-12-23"                # 留空则用价目表的 version
      pricing:                # 只写要改的字段，其余沿用下层
        volcengine/deepseek-v4-1-flash-261017:
          input: 2.0        # 元 / 1M tokens（高峰未命中）
          cached_read: 0.04 # 元 / 1M tokens（缓存命中）
          cached_write: 0.0
          output: 8.0       # 元 / 1M tokens
```

- 价格表按 `provider/model` 匹配；`zhipuai/*`（Coding Plan 订阅额度）按标价折算，
  是「等价成本」不是实际扣费。
- 没配价的型号成本留空（`NULL`），界面显示 `—`，不会假装是 0；官方标免费的型号
  才是 `¥0.00`。`/api/v1/usage` 的 `totals.cost_usd` 在一条都没价时返回 `null`，
  并给出 `unpriced_requests` 计数，用量页据此提示金额不完整。
- 成本会写回响应的 usage，所以每轮卡片、会话用量页、`/api/v1/usage` 都用同一份数字。
- 币种随 usage 一起返回（`cost_currency` / `totals.currency`），界面按它显示 `¥` 或 `$`。
- 改价后要改 `price_version`（或价目表的 `version`），历史账单不会因为改价失真。

## 5. Agent 侧纪律（写进 prompt）

`src/portico/kernel/prompt.py` 里对工具用法的约束：

- 读文件用 `read` 的 `offset/limit`，或用 `grep` 定位后再局部读；不要 `cat/sed` 整文件打印
  （整段会进上下文，之后每一轮都要重新付费）；
- 同一个文件不要在一轮里反复整读；先搜符号，再读附近的行；
- 全量校验（`tsc` / `vitest` / `e2e`）在关键节点跑一次，失败先读报错，不要原样重跑；
- 上下文是预算：工具结果会一直跟随，能用短输出就别打全量。

## 排查清单

怀疑某次对话烧钱时，按这个顺序看：

1. `usage_events` 按 `conversation_id` 汇总：哪个 turn 的输入 token 最大；
2. `session_events` 里 `type='usage'` 的逐轮记录：每轮输入是否贴着压缩阈值；
3. 同一份记录里的 `cached_tokens`：如果大量轮次只有 system+tools 那几百 token 命中，
   说明前缀每轮都在变（压缩太勤），先看第 2 条；
4. `context.compacted` 事件：一个 turn 里压了几次、每次裁掉多少；
5. 工具调用分布：`bash` 里同一类命令（装依赖、跑测试）占了多少轮。

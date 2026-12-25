# 复盘：2026-12-24 线上「费用计算」会话——342 回合只读不写

> 对象：`sess_ebc226ac28b04bac`《费用计算》，出事的是第 8 轮 `req_b6cce46027a4400b`（用户消息「继续P1的开发」）。
> 数据：线上 `api_v1.db` / `portico.db` 只读查询（宿主 `ali_hy`；出事时在跑 0.1.117——0.1.118 是 12-24 10:06 才部署的，当前 0.1.120）。
> 结论先行：**不是模型不肯写，是压缩抖动（compaction thrash）把「刚读到、正准备改的那段代码」反复从上下文里删掉，模型每次都得从头再设计一遍；26 次压缩、246 个回合在重画同一份 `tiers` schema，342 个回合一次 `write`/`edit` 都没发出，最后靠用户手动停止。**

## 1. 事实

### 1.1 这一轮做了什么

| 项 | 值 |
|---|---|
| 用户消息 | `继续P1的开发` |
| 起止 | 07:33:50 → 09:10:59（UTC），**97 分 30 秒** |
| 模型回合 | **342** |
| 工具调用 | **342**：`bash` 240、`read` 98、`todo_write` 3、`web_search` 1 |
| 写操作 | **0**（`write` 0 / `edit` 0 / `git_commit` 0 / `present` 0） |
| 结束方式 | `turn.end{status=cancelled, duration_ms=5849788, rounds=342}`，用户点停止 |
| token | 输入 **16,042,646**（缓存命中 14,305,408）、输出 921,165、其中推理 **887,029**（占输出 96%） |
| 工具结果体积 | **1,107,947 字符**，中位 2,899、p90 5,774（对比 P0 轮：348,525 字符，中位 251） |

模型一共只说了 5 句话，全在「再确认一下就动手」：

| 回合 | 时间 | 原话 |
|---:|---|---|
| 26 | 07:38 | `P1 先看清三个子项的落点，再动手。第一步：把价目表逻辑提到内核…` |
| 42 | 07:43 | `I have the shape of the code. Let me check the pipeline turn timestamps and the meter tests' cost style before editing.` |
| 57 | 07:47 | `Plan is clear. Let me set up the task tree and look at the last unseen pieces of the meter.` |
| 204 | 08:25 | `I have the plan in context. Let me check a few remaining integration points before editing.` |
| 227 | 08:33 | `Now let me look at the remaining pieces I need: Price, Config, the Kimi rows, and the meter's query helpers.` |

**08:33 之后到 09:11 的 115 个回合，一个字都没有**，只有工具调用。

### 1.2 读了什么

- `read` 98 次、只涉及 **11 个文件**，其中 `plugins/meter_sqlite/portico_meter_sqlite.py` 被读 **57 次**；
  该文件 898 行，累计送进上下文 **7,021 行**（7.8 倍全文），**68/98 次读的每一行此前都读过**（纯重复）。
- `bash` 240 次里 grep 110、`sed -n` 101、cat 9、ls 7、git 5、wc 3、python 探针 5；**写命令 0**。
  237/240 条命令互不相同，所以「重复调用提醒」一次都没触发。
- 同一批符号被反复检索：`price_for` 11 次、`load_pricing` 8 次、`SqliteMeter` 8 次、`price_version` 8 次、`cache_write_tokens` 8 次。

### 1.3 上下文发生了什么

| 指标 | 值 |
|---|---|
| 压缩窗口 | 131,072（`context_window_source=caps.compaction`，即 flash 的保守压缩窗口） |
| 轮开始时压缩 | 丢 **1,064** 条、留 553 条，估算 334,663 → 86,218 token，摘要 **11,725 字符** |
| 轮内压缩 | **26 次**（items 数骤降，对应输入 token 从 ~110k 回落到 30–40k） |
| 压缩间隔 | 平均 **13 个回合 / 3.7 分钟** |
| 每回合输入 | 平均 46.9k，峰值 123k（就在压缩前） |

轮内压缩点（`request.bound` 里 items_count 骤降的回合）：

```
28 38 46 54 62 84 102 112 123 132 142 149 156 164 199 217 225
244 252 258 265 291 304 322 329 338
```

### 1.4 推理里在干什么

推理内容落在 `assistant.stream` 的 `reasoning-chunks` 里，343 个回合中 321 个有内容，合计 **3.07M 字符**（平均 8.9k/回合）。
其中：

- **246 个回合**在重新写 `tiers:` 的 YAML schema；
- **231 个回合**出现「let me design / let me plan / 设计 / 方案」这类起手式；
- 同一份设计至少被从头画了 6 个不同版本（`when: {input_ge}` / `min_input` / `input_tokens: {gte}` / `PriceRule.base` / `Tier` dataclass …），
  出现在第 101、150、201、262、301、327、341 回合——**直到被停止的最后两个回合，它还在「Now let me plan the implementation concretely」**。

## 2. 根因链

```
P1 任务需要「精确的 old_string」才能 edit（价目表 schema、meter 选档、迁移、CLI、测试、文档 ≈ 6 处）
        │
        ├─(1) 用 sed -n 100~200 行/次、read limit 中位 120 行的方式取证
        │      → 每回合工具结果中位 2,899 字符（P0 只有 251，11 倍）
        │
        ├─(2) 上下文 13 个回合就顶到 131k 窗口的压缩阈值（~98k）
        │      → 一轮里压缩 26 次
        │
        ├─(3) 每次压缩把「刚读到的代码 + 刚定下的 schema」换成摘要
        │      → 模型下一回合确实不在上下文里了
        │
        ├─(4) 于是重新 grep/sed/read（68 次纯重复读，其中 35 次落在压缩后 6 回合内）
        │      重新设计 tiers（246 个回合）→ 回到 (2)
        │
        └─(5) 没有预算/没有看门狗/命令不重复/审批全自动
               → 342 回合、97 分钟、16M 输入 token，只有用户点停止能中断
```

关键点在于 **`edit` 需要精确原文**：摘要里不可能有 900 行文件的确切片段，所以「压缩掉了」等于「必须重读」，
而重读又会立刻把窗口顶满、再次触发压缩。P1 的每一步都在这个环里，永远走不到「写」。

### 2.1 为什么同一会话的上一轮写得出来

| 轮次 | 回合 | 轮内压缩 | 工具结果中位 | 写操作 | 首次写在第几次调用 |
|---|---:|---:|---:|---:|---:|
| 第 1 轮（要方案） | 228 | 7 | 1,264 字符 | 14 | — |
| P0 实施轮 | 381 | 8 | **251** 字符 | **49** | 第 **78** 次 |
| **P1 轮** | **342** | **26** | **2,899** 字符 | **0** | **从未** |

同模型、同会话、同样的「读一大堆」习惯：P0 靠大量小 `grep`（中位 251 字符）把上下文增速压住，
8 次压缩、第 78 次调用开始写、之后写了 49 次。P1 改成大段 `sed -n` 倾倒，压缩密度是 P0 的 3.6 倍，
就再也没跨过那道「开始写」的坎。

## 3. 它不是什么（排除项）

| 猜测 | 证据 | 结论 |
|---|---|---|
| 写操作被审批/沙箱挡住 | `approval_mode: auto`；342 次调用 342 次 `completed`；真正报错的命令只有 2 条（复合命令里 grep 了一个不存在的 `manifest.py`、uv 缓存路径不存在），其余 `No such file` 都是 grep 出来的源码文本 | 排除 |
| 工具坏了 / 结果截断 | 所有 `read` 都返回正常正文，无截断提示 | 排除 |
| 提示词缺工具规则（12-14 那次的根因） | 0.1.117 的 `prompt.py` 已含 `tool:read`「同一文件一轮内反复整读几乎都是浪费」与 `tool:bash`「不要用 cat/sed 打印整文件」，且已下发 | 排除（规则在，但解决不了压缩抖动） |
| 上下文超窗 / 压缩失败 | 压缩全部成功，输入 token 始终 ≤123k | 排除（是压得太勤，不是压不动） |
| 任务本身太难 | 设计在推理里反复收敛到同一套 `tiers` 语义，说明不是想不明白，是记不住 | 排除 |
| 用户没给清楚指令 | 用户说「继续P1的开发」，方案文档 §10 有 P1 清单 | 排除（文档里 P1 标着「另一个 PR」，是轻微的额外犹豫，不是主因） |

## 4. 结构性缺口（这次真正暴露的）

1. **压缩不区分「可丢」与「马上要用」**：`sed`/`read` 出来的代码和闲聊一样被同等对待，最需要的精确片段先被压掉。
2. **轮内没有只读护栏**：`max_turn_input_tokens=0`、`max_turn_cost=0.0`；`stall_reminder_rounds`/`stall_stop_rounds`
   在 0.1.120 里只剩配置迁移提示（「停滞看门狗已移除，不再限制只读回合」）；重复调用提醒只认「完全相同」的命令，
   237/240 条不同，全程 0 次提醒（逐回合的 `request.bound` 里扫「提醒/停滞/重复/reminder」全部零命中，
   事件类型里也没有任何提醒类事件）。
3. **进度不可见**：`turn.progress` 不落库，界面上只看到「一直在思考」，用户 97 分钟后才知道要停。
4. **设计只活在上下文里**：schema 决策没有落到任何文件/todo 字段，压缩一次就归零；`todo_write` 被重写 3 次、
   id 每次都不一样，第一项永远是 `in_progress`。
5. **顺手记一笔**：这一轮在 `portico.db` 的 `cost_usd` 是 `NULL`（价目表没有 volcengine 行，`price_version=unknown`），
   「费用计算」会话自己反而算不出钱。

## 5. 建议

> 「压缩保留热数据」一条已经展开成独立设计稿：
> [`docs/compaction-hot-layer-plan.html`](compaction-hot-layer-plan.html)（HLCC：热度分层压缩，含主流方案横评与取舍）。

### P0

1. **压缩要认「热数据」**：最近 N 个回合里被 `read`/`grep` 命中过的文件片段（或当前 todo 项的编辑目标）不参与压缩，
   或压缩时把它们的「文件+行号区间」写进摘要，让模型知道「哪段读过、在哪」，而不是只剩一句「读过 meter」。
2. **提前落盘**：读到某个回合还没动笔就先写骨架（新文件 `pricing.py`、schema 注释、迁移 SQL），
   `edit` 的原文用 `read` 现场取 30 行即可——持久化状态比上下文里的记忆便宜得多。
3. **只读护栏按比例而不是按「停滞」**：连续 K 回合（例如 20）写操作为 0 且只读命令占比 >90% → 先提醒、再不收敛就停，
   并在 `turn.end` 里写 `finish_reason=readonly_loop`，不要再等用户手点停止。
4. **工具层去重**：`read` 记住本轮已返回过的区间，同区间重复读直接回「这段上文已给过」；`bash` 里 `sed -n`/`cat` 超过阈值时提示改 `read`。
5. **压缩窗口复核**：flash 的 `_FLASH_COMPACTION_WINDOW = 131_072` 是按「十几万后只回计划」拍的；这次在 40–110k 就已经抖成这样，
   建议对「实施类」轮次放宽到 256K（或按 todo 阶段切换），再观察压缩次数与首次写操作的距离。

### P1

6. 压缩摘要增加结构化字段「已拍板的设计决策」，避免同一份 schema 被重画 246 次。
7. `turn.progress` 落库（至少每 10 回合一条），前端显示「第 n 回合 · 工具 m 次 · 已改 x 个文件」。
8. 补 volcengine 价目表（方舟 deepseek-v4-1-flash/pro），否则这批会话的费用永远记不上。

## 6. 复现查询

```bash
ssh ali_hy 'python3 - <<PY'
import sqlite3, json
c = sqlite3.connect("file:/opt/zportico/data/api_v1.db?mode=ro", uri=True)
sid, T = "sess_ebc226ac28b04bac", "sess_ebc226ac28b04bac:req_b6cce46027a4400b"
# 1) 轮次与 token
print(c.execute("select payload_json from session_events where session_id=? and turn_id=? and type=\"turn.end\"", (sid, T)).fetchone()[0][:300])
# 2) 每回合 items 数（压缩点 = 骤降）
rows = [json.loads(p) for (p,) in c.execute(
    "select payload_json from session_events where session_id=? and turn_id=? and type=\"request.bound\"", (sid, T))]
print([(r["round"], r["request"]["items_count"]) for r in rows][:60])
PY'
```

工具统计（`messages` 表）：`item_type='function_call'` 的 `meta_json.name` 计数即可，
`function_call_output` 的 `content_json` 长度求和即工具结果体积。

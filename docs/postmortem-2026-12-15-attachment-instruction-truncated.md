# 事故复盘：zos「设计方案」会话的指令正文被截断

日期：2026-12-15　线上版本：0.1.87（`:dev` 镜像）　会话：`sess_f6c347397d884918`

## 一句话结论

指令正文没有在存储或界面上丢，丢在**发给模型之前**的上下文压缩：20 份 HTML 附件（1.57 MB）
挤在同一条用户消息里，压缩器按「整条消息一个比例」截断，把 20 字的任务指令砍到只剩 3 个字
（`将这些…（内容已被压缩截断）`），而占 99.98% 字符的附件正文只被砍掉 15%——留下的全是材料，
丢掉的恰好是任务本身。

## 现场（每个数字都能指着命令跑出来）

线上留痕（`session_events` 的 `turn.context` 事件里带 `compactions`）：

```bash
docker exec zportico python3 -c "
import sqlite3, json
c = sqlite3.connect('file:/data/api_v1.db?mode=ro', uri=True)
row = c.execute(
    \"select payload_json from session_events where session_id=? and type='turn.context'\",
    ('sess_f6c347397d884918',)).fetchone()
print(json.dumps(json.loads(row[0])['compactions'], ensure_ascii=False, indent=1))
"
```

```json
{
  "trigger": "pressure",
  "dropped_count": 1,
  "estimated_tokens_before": 387254,
  "estimated_tokens_after": 57732,
  "context_window": 128000,
  "summarized": false,
  "dropped": [{
    "action": "truncate", "index": 0, "role": "user",
    "chars_before": 1234426, "chars_after": 186628,
    "estimated_tokens_before": 382075, "estimated_tokens_after": 52553
  }]
}
```

| 事实 | 数字 | 怎么查的 |
|---|---|---|
| 附件 | 20 份 HTML，1,644,860 字节 | `select count(*), sum(size) from attachments where session_id=?` |
| 展开后正文 | 1,234,426 字符 | 附件按 `expand_parts` 内联后 `len(item.text())` |
| 该条消息估算 | 382,075 token | `estimate_item_tokens(item)` |
| 整请求估算 | 387,254 token | `estimate_request_tokens(req)` |
| 部署 | `volcengine/deepseek-v4-1-flash-261017`，`caps=null` | `request.bound` 事件里的 `deployment` |
| 窗口 | 128,000（**兜底值**，非真实窗口） | 目录查不到 → `fallback_context_window` |
| 触发线 | 0.75 × 128,000 = 96,000 | `CompactionPolicy.should_compact` |
| 旧截断比例 | 0.1510 | 复算见下 |
| 指令段 | 20 字 → 14 字符（`将这些…（内容已被压缩截断）`） | `request.bound` 的 `items[0].parts[0]` |
| 附件段 | 50,448 → 7,629 字符（15.1%） | 同上 `parts[1]` |
| 实际发送 | 每轮 83,796~88,140 input token，7 轮合计 599,832（cached 511,360） | `session_events` 的 `usage` 事件 |

真实窗口（方舟官方）：`deepseek-v4.1-flash` 上下文窗口 **1024K = 1,048,576 token**
（<https://www.volcengine.com/docs/82379/2197085>）。也就是说，线上按 128K 判「装不下」，
实际装了 38.7 万 token 还差得远——**这个请求本来根本不需要被截断**。

## 根因链

**真正的根因（两个，缺一不可）**

1. **附件内联没有总量预算**（`plugins/api_v1/portico_api_v1_attachments.py`）：
   `Limits` 只有单文件上限 `inline_text_bytes=200KB` 与图片总量预算，没有「一次请求内联文本的
   总量」上限。20 份 60~100KB 的文档于是**全部原文**进上下文（1.2M 字符）。
2. **截断只有一个杠杆，且对同一条消息内的所有文本分段等权**
   （`src/portico/kernel/compaction.py`）：`truncate_oversized_items` 按整条消息算一个
   `keep_ratio`，再把它套到该消息的每个文本分段上。20 字的指令与 5 万字的附件被当成同质文本，
   于是指令被连坐砍到 3 个字，附件只砍掉 15%。

**次生根因（放大伤害，不独立成因）**

3. **窗口查不到就按 128K 兜底**（`plugins/context_compaction/portico_context_compaction.py`）：
   该型号既没有 `caps.context_window`，也不在 LiteLLM 目录里（`model_cost` 中没有
   `volcengine/deepseek-*`），于是落到 `fallback_context_window=128000`，
   38.7 万 token 的请求被判成超窗三倍。
4. **用户消息保护写死在 `start > 0`**：保护分支只在「确实裁掉了历史」时生效；本次
   `select_keep_slice` 只有一条消息、`start=0`，恰好落进最不该被截的分支。

**表面现象**：模型回复里说「我看到的指令正文被截断了（只留下『将这些…』）」。

## 本批改动（A+B+C）

| | 改了什么 | 位置 |
|---|---|---|
| **A** | 分层截断：消息的第一个文本分段是任务锚点（保原文），其余大段是载荷，削减量由载荷承担；锚点最后才动，且按比例削（长任务描述不会被一刀切掉） | `src/portico/kernel/compaction.py`：`split_message_tiers` / `shrink_message` / `_cut_tier` |
| **A** | 保护区里的条目最后才动（别的都削完还装不下才动它），且走的还是分层规则 | 同上：`truncate_oversized_items` |
| **B** | 文本附件内联总量预算 `max_inline_text_bytes_total`（默认 512KB），按「最近优先」分配，超预算的旧附件退化成带文件名的占位 | `plugins/api_v1/portico_api_v1_attachments.py`；配置项 `attachment_text_total_kb` |
| **C** | 窗口来源可见（`caps`/`catalog`/`config`/`fallback` 进压缩留痕）；窗口是**猜的**时不再按压力主动裁内容，交给上游真的报溢出再压（那条路也走分层规则） | `plugins/context_compaction/portico_context_compaction.py`；`CompactionResult.context_window_source` |

### 真实现场回放（同一份数据、两套算法）

把线上那条会话的 20 份附件与原指令取到本地，同一套预算（128,000 × 0.6）跑新旧两套算法：

| | 旧算法（线上正在跑） | 新算法（本批） |
|---|---|---|
| 指令段 | `将这些…（内容已被压缩截断）`（14 字符） | `将这些文档归档到doc目录下的合适路径下`（20 字符，原样） |
| 附件段（第一份） | 50,448 → 7,629 字符（15.1%） | 50,448 → 10,150 字符（20.1%） |
| 整条消息 | 382,075 → 52,553 token | 382,075 → 71,703 token（预算 76,800 内） |

B 在真实现场上的效果（默认 512KB 总量预算）：**7 份内联**（514,320 字节）、**13 份退化成占位**，
占位里带文件名与「内容未随请求上传」说明，指令段不受影响。

## 判别力清单（落地前钉住、必须能变红）

1. 一条用户消息 = 20 个大附件 + 20 字指令 → 发给模型的指令段必须等于原文
   （`test_truncate_keeps_task_instruction_and_cuts_attachment_payload`）
2. 同上且总量超预算 → 必须出现载荷截断标记，且指令仍完整
   （`test_compaction_keeps_task_instruction_when_attachments_are_huge`）
3. 单条消息超预算（`start == 0`）→ 用户消息仍被保护
   （`test_protected_item_is_shrunk_only_as_last_resort`）
4. 窗口未知 → 不按压力裁剪，且留痕里 `context_window_source == "fallback"`
   （`test_unknown_window_does_not_truncate_on_pressure`）
5. 回归：单文件超 `inline_text_bytes` 的文本附件仍按上限截断
   （`test_text_attachment_is_truncated`，改动前后都绿）
6. 回归：图片总量预算仍按「最近优先」退化成占位
   （`test_expand_items_respects_image_budget`，改动前后都绿）

**对照变异必须 0 红**（本次逐条验过，撤回修复后相应用例变红）：

| 变异 | 结果 |
|---|---|
| 分层截断 → 整条一个比例（还原线上旧逻辑） | 压缩用例 **5 条红**，其中指令段变成 `…（内容已被压缩截断）`——与线上逐字一致 |
| 未知窗口不再跳过压力裁剪 | `test_unknown_window_does_not_truncate_on_pressure` 红 |
| 文本总量预算失效 | 附件用例 **2 条红**（5 份全内联 vs 预期 2 份） |

## 破坏性变更预警与仍不能删的护栏

- **B 是用户可见的行为变更**：一次贴很多文档让模型全读，改成「只内联最近的一部分，其余留文件名」。
  已在占位文案里写明「需要内容请让用户改用仓库里的文件或分段提供」，但语义变了。
- **C 会抬高单轮 token 消耗**：窗口登记成 1M 之后，38.7 万 token 的请求不再被提前砍，
  一次 7 轮的工具循环因此可能多花几百万 input token（本次那次就是 599,832）。
  B 的总量预算是这件事的对冲——两者要一起上。
- **仍不能删的护栏**：工具调用与结果的配对完整性（`select_keep_slice` 的 `_pair_key`）、
  `keep_recent_items` / `min_kept_items` 下限、「压缩留痕只进事件流不进 surface」的约定。
- **不要改回**：截断比例一旦回到「整条一个比例」，任务指令就会再次被连坐砍掉。

## 遗留

1. **窗口登记（部署侧，本次未动线上配置）**：方舟官方给的窗口是 1,048,576 token，
   部署后需在 `/opt/zportico/config/models.yaml` 顶层加：

   ```yaml
   context_windows:
     volcengine/deepseek-v4-1-flash-261017: 1048576
   ```

   `registry._with_capabilities` 会把它填进 `caps.context_window`，压缩器的窗口来源随之从
   `fallback` 变成 `caps`。**顺序要求**：先上代码（B 的总量预算），再登记窗口，
   否则会出现「不再截断但也没省 token」的窗口期。

   补记（`feat/model-capabilities` 批次）：网关现在内置了这批型号的能力表，
   方舟的 `deepseek-v4-1-flash` 窗口（1024K）与思考档位直接来自内置表，
   上面这段 `context_windows` 登记变成可选（仍可用于覆盖内置值）。
2. **压缩留痕对用户不可见**：裁剪记录只挂在 `turn.context` 事件的 `compactions` 里，
   界面上看不到「这条消息被压缩过」。可另开一批做消息气泡上的提示与展开明细。
3. **结构性方案（E，另开台账）**：附件统一走「文件引用 + 工具读取」，不做全文内联。
   这次只是给总量预算加了闸，模型仍然要先吃下几百 KB 才轮得到工具。

## 复现与核对命令

```bash
# 1) 线上压缩留痕（裁了什么、窗口多大）
docker exec zportico python3 -c "
import sqlite3, json
c = sqlite3.connect('file:/data/api_v1.db?mode=ro', uri=True)
row = c.execute(\"select payload_json from session_events where session_id=? and type='turn.context'\",
                ('sess_f6c347397d884918',)).fetchone()
print(json.dumps(json.loads(row[0])['compactions'], ensure_ascii=False, indent=1))
"

# 2) 模型这一轮实际收到什么（每段的字符数与前 40 字）
docker exec zportico python3 -c "
import sqlite3, json
c = sqlite3.connect('file:/data/api_v1.db?mode=ro', uri=True)
row = c.execute(\"select payload_json from session_events where session_id=? and type='request.bound'\"
                \" order by seq desc limit 1\", ('sess_f6c347397d884918',)).fetchone()
req = json.loads(row[0])['request']
for part in req['items'][0]['parts'][:3]:
    print(part['chars'], repr((part.get('text') or '')[:40]))
"
```

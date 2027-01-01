# 持久上下文视图 P2（阈值/校准/facts 转正）实施说明

对应方案：`docs/context-management-refactor.html`（v0.4）§6.1–§6.3、§5.3.1、§5.4、§8 的 P2。
P1 的落库/装配/anchors/pins 见 `docs/context-surface-p1.md`。

## 阈值按退化点 D 归一

- `model_caps` 新增 `degradation_token`（D，输入 token）。flash 类型号内置
  `85,000`；`models.yaml` 的 `model_caps[provider/model]` 可覆盖，且不得大于
  `compaction_window`。
- 未标定 D 的型号回退 `D = min(0.6 × window, 120,000)`，日志/事件里
  `degradation_source=fallback`。
- 触发线：`trigger = min(D, 0.75 × window)`（窗口只做兜底）。
- 压后目标：`target = clamp(0.30D, fixed + 8,000, 0.5D)`，且 `target < trigger`；
  `fixed = system + tools + 4,000（checkpoint 上限）+ anchors`。
- 退化目标（供 P3 使用）：`degrade = clamp(0.20D, fixed + 4,000, target)`；
  `fixed + 4,000 ≥ target` 时不可下调，只告警。
- 同 turn 重压线就是 `trigger`，删除 0.85×W 的滞后线。
- 窗口 `< 64K` 的小模型/测试窗口退回旧比例阈值（`pressure_ratio` /
  `target_ratio`），因为 `fixed` 与窗口同量级，按 D 归一会算出负数。

## anchored 校准

- `session_context_state` 记录 `last_observed_tokens`（上一轮真实
  `usage.input_tokens`）、`last_estimate_tokens`（该轮请求估算）、`observed_at_seq`
  （对应 surface 的 material cutoff）。
- 每轮模型调用结束由管线写入 observed；压缩入口写入本轮估算，压后修正为
  `after`。下一轮：
  `calibrated = observed_prev + (estimate_now − estimate_prev)`。
- `observed_at_seq < material_through_seq`（前缀已被压走）或型号/部署切换时，
  回退 `estimate × 1.1`。
- 诊断字段：`calibration_delta = estimate_now − estimate_prev`（本轮估算增量）、
  `calibration_bias = observed_prev − estimate_prev`（上一轮估低了多少，正 =
  低估、负 = 高估）；`context.compaction.end`（含 skipped）与
  `context.compacted` 的 `layers` 都会带出。
- 只有 P1 的旧字段、还没有 surface 时，有真实值就取 `max(observed, estimate)`。

## facts 转正

- facts 总是渲染：checkpoint = 固定 preamble + `<facts>` + `<compacted-summary>`
  + 句柄；渲染顺序固定，同一 revision 逐字节稳定（没有 shadow 开关）。
- 跨代合并：上一版 facts + 本轮确定性 seed（goal / 在改文件 / decision /
  next_step）。goal 冲突时旧条目标「已过期」留档；constraint 去重；
  decision/file/failure 同主题保留最新；next_step 只留一条。
- 预算：按 kind 上限（goal 3 / constraint 8 / decision 12 / file 15 / failure 9 /
  next_step 1）、总 48 条、6,000 字、单条 200 字收敛；到顶先把已过期/已解决条目
  降级为索引，不静默丢。
- 证据：新出现的 goal/constraint 必须有 evidence，且与被引消息至少 20 字逐字
  重合；decision/file/failure 的关键标识（路径/数字）至少一个出现在被引消息，
  否则降级为索引；越界/不存在直接拒绝落 surface。跨代保留的旧 fact 不重新
  判区间。
- 压缩插件里的 decision-ledger 已删除（`LedgerConfig` 不再存在）；内核
  `heat.build_ledger` 仅供 compaction-eval 评估使用。

## 摘要原料与预算

- 正常一代：上一版摘要放在独立 `<prior-checkpoint>` 块（只承接叙事，不作为
  新证据/用户指令）+ 增量原文（seq > 上一版 material_through）+ facts。
- 8 段按 `checkpoint_section_caps`（900/400/1200/800/600/600/200/1300）裁剪，
  总长仍超时按方案顺序把可恢复段置 `(none)`；Primary 只精简不删除。
- 输入超过 `summary_input_budget_tokens`（480k）时走**全量原文分块重摘**：
  按 `summary_chunk_tokens`（40k）切块，map 阶段每块产出 mini-narrative +
  facts 候选；超过 `summary_max_chunks`（12）层再逐层 reduce；最后用
  `SUMMARY_INSTRUCTION` 合成 8 段。同一 material range 只重摘一次
  （`context_checkpoints.recount=1` + `recount_exists` 守卫）。原文从
  `context_range_items(evidence_from, cutoff]` 读取，不拿上一版摘要当原料。
- 模型可以在摘要末尾输出 `<facts-json>`：`constraint/decision/file/failure/
  next_step` + 逐字 `quote`，由 `resolve_fact_quotes` 解析成 evidence；
  `action=drop` 只作用于上一版 facts（goal/constraint 不许 drop，`<prior-facts>`
  会随摘要原料给出）。没有 quote 的 constraint 直接丢弃。

## 配置

`plugins.context.compaction.config` 新增/变更：

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `degradation_token` | `null` | 覆盖 model_caps 的 D |
| `target_of_d` / `degrade_of_d` | `0.30` / `0.20` | target/degrade 与 D 的比例 |
| `min_available_tokens` / `degrade_min_available_tokens` | `8000` / `4000` | 可用预算下限 |
| `target_cap_tokens` | `150000` | target 绝对上限 |
| `calibration_clamp` | `[0.3, 4.0]` | 标量兜底比例上下界（anchored 不用） |
| `checkpoint_section_caps` | 8 段预算 | 无配置时用内置表 |
| `facts_max_items` / `facts_max_chars` / `fact_max_chars` | `48` / `6000` / `200` | facts 预算 |
| `summary_input_budget_tokens` | `480000` | 超过则标记并退回全前缀 |
| `summary_chunk_tokens` / `summary_max_chunks` | `40000` / `12` | 全量重摘的分块/层上限 |
| `recompact_ratio` | 已删除 | 同 turn 重压线 = trigger |

## 测试

- `tests/kernel/test_model_caps.py`、`test_registry.py`：D 默认 85k、覆盖与校验。
- `tests/plugins/context_compaction/test_context_compaction_p2.py`：T1/T2、same-turn、
  anchored（可用/陈旧/跨 turn）、facts 合并与预算、证据校验、摘要原料有界、
  facts 在 summary 之前。
- `tests/plugins/api_v1/test_api_v1_context_surface.py`：facts 进入下一轮请求、
  observed/estimate 状态落库、全量重摘的 recount 标记。
- `src/portico/kernel/compaction_eval.py`：EvalConfig 增加 D 归一参数与
  `legacy_ratio_mode` A/B，`gate_failures()` 按 §9.2 门禁；`scripts/compaction-eval.py
  --strict` 已改用同一套门禁。评估器仍用 ledger 模拟（facts 证据率为 n/a，
  由插件侧用例覆盖），T4 只算预算不模拟 filler。

## P2 的确定性边界

- 8 段摘要与 facts 候选由模型生成；facts 的渲染、goal 短陈述、去重与预算由
  确定性代码完成，goal 文本不接受模型改写。
- `quote` 解析只认逐字子串；模型瞎编的引文会被丢弃（constraint 整条丢，
  其他 kind 允许无证据）。

## P3

filler ≥2 → T4 degrade、poisoned 标记与暂停 goal、占位变体/前端化、工作令牌
拒绝 reset、`recall(seq_range)` 均已在 `docs/context-surface-p3.md` 落地。

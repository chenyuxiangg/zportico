# 压缩修复完整方案：先落库、再裁剪，失败不销毁

> 版本基线：Portico 0.1.158（= 线上版本）。对象是《特性开发2》暴露的那条链路：
> `plugins/context_compaction/portico_context_compaction.py` 的压缩事务 +
> `plugins/api_v1` 的 surface 存储 + `src/portico/kernel` 的收口与计量。
> 相关分析：`docs/analysis-2027-01-02-feature-dev2-readonly-loop.md`、
> `docs/analysis-2027-01-02-compaction-vs-dsh.md`（含 DSH 对照实验）。

## 0. 一句话

压缩改成**一个事务**：先提交 checkpoint，成功才把裁剪应用到本轮请求；失败按
「L1 最小 checkpoint → L2 复用上一代 → L3 不压缩」逐级降级，**任何失败都不丢历史**。
配套把保留区从「8 条消息」改成 token 预算、把触发点从「真实 4.8 万」抬到 15 万，
并用 filler 护栏与四项指标做灰度门禁。

**验收标准（线上可度量）**

| 指标 | 现状 | 目标 |
|---|---|---|
| 同一提示词的首写时间 | ∞（7 小时 0 次写） | ≤ 10 分钟（DSH 对照 4.7 min） |
| checkpoint 落库率 | 0/22 | ≥ 95%（每次 `compacted` 都有 `surface.status∈{committed,reused}`） |
| 「全量重压」事件（`estimated_before > 0.5W` 且 compacted） | 每轮起手一次（572k→20.8k） | 0 |
| 压缩后 3 轮内同文件重读 | 4 文件 × 8 轮 | ≤ 1 次/文件 |
| filler 率（`filler_rounds / rounds`） | 未统计 | 不高于灰度前基线 |

## 1. 缺陷清单与对策

| # | 缺陷 | 位置 | 对策（本方案） |
|---|---|---|---|
| D1 | 落库有 7 条失败路径，其中 3 条**静默 return** | `_persist_compaction_surface` `:1595-1745` | 全部收敛成 `_skip(reason)`，进日志 + `result.layers["surface"]` |
| D2 | 先裁剪、后落库：落库失败仍按裁剪后的请求发给模型 | `compact()` `:1513-1550` | 调换为「构造候选 → 提交 → 成功才生效」，失败返回原请求 |
| D3 | 摘要为空 / 结构校验失败 → 只裁不摘（零摘要） | `_valid_summary` `:355`、回退裁剪 | L1 最小 checkpoint（facts + next_step + 上一代摘要） |
| D4 | `objective_seq` 缺失直接 return | `:1637` | 三级回退：`objective → last_user → material_from` |
| D5 | facts 证据校验失败整批放弃 | `:1690-1700` | 逐条丢弃坏 fact，其余入库，记录 `facts_dropped` |
| D6 | CAS 冲突只 `log.info` | `:1726` | 读回 surface：已覆盖 → 复用；未覆盖 → 带新 revision 重试一次 |
| D7 | 保留区 8 条消息、触发点真实 4.8 万 | `:142`、`:1008-1011`、`models.yaml` | 保留按 token 预算；D 150k 灰度；锚定校准修好后自动纠偏 |

## 2. 目标设计

### 2.1 三条不变量

1. **不落库不裁剪**：`CompactionResult.request` 是发给模型的东西——提交失败就返回原 `req`。
2. **失败必留痕**：每个跳过分支带 `reason`，`context.compacted` 与 `context.compaction.skipped` 都能查。
3. **表结构不变**：`context_checkpoints` / `session_context_state` 已经能表达全部状态；线上 0 行是路径问题。

### 2.2 压缩事务时序（新）

```
每个请求（pre-step）
  ├─ measure()                     压力未过线 → 直接返回（复用 surface，不重压）
  ├─ pruner.prune()                只改本次请求的工具结果（热区豁免）
  ├─ measure()                     仍不过线 → 返回
  ├─ 选段：retain_tokens 从尾部累加 → 对齐工具配对 → 得到 cutoff
  ├─ 生成摘要（失败 → L1 最小 checkpoint）
  ├─ 组装 candidate（新的 request + result）
  ├─ commit(surface)  ──────────────┐
  │    ├─ ok         → 提交成功       │  ← 事务边界
  │    ├─ conflict   → 读回复用/重试  │
  │    └─ error      → L2 复用上一代  │
  ├─────────────────────────────────┘
  ├─ 成功 → 返回 candidate（裁剪生效）+ observe(after)
  └─ 失败 → 返回 req（不裁剪）+ observe(before) + skip 事件
```

关键：`commit` 需要的 `material_from/through_seq`、`evidence_*` 在选段阶段就已经算好，
不依赖请求对象，所以**调换顺序不需要重算**。

### 2.3 降级阶梯

| 级别 | 触发 | 行为 | 事件 |
|---|---|---|---|
| L0 | 正常 | 摘要 + facts 落库 | `surface.status=committed` |
| L1 | 摘要为空/结构不合规/调用失败 | 用 `facts(逐条) + next_step + 上一代摘要` 生成最小 checkpoint（`quality=minimal`）落库 | `committed` + `quality=minimal` |
| L2 | commit 异常、CAS 冲突未解 | **不写新 checkpoint**，复用上一代 surface 的前缀；本轮不裁剪 | `surface.status=reused/error`，`context.compaction.skipped` |
| L3 | 无安全 cutoff / 能力缺失 | 本轮不压缩 | `skipped(reason)` |

### 2.4 surface 状态机（不变）

`none → committed(active) → superseded`；`poisoned` 由 T4/filler 单独置位，本方案不改其语义。

## 3. 详细改动

### 3.1 `plugins/context_compaction/portico_context_compaction.py`

**3.1.1 Config 新增字段**

```python
persist_surface_mode: Literal["best_effort", "strict"] = "best_effort"  # 灰度开关
retain_tokens: int | None = None          # 显式保留预算；None = 由 retain_ratio 推导
retain_ratio: float = 0.16                # 与 DSH 对齐：0.16 × (W − O)
retain_max_fraction_of_trigger: float = 0.4   # 保留预算不得超过触发点的 40%
minimal_checkpoint: bool = True           # L1 开启
```

保留预算解析：

```python
retain = min(
    self._cfg.retain_tokens or int(self._cfg.retain_ratio * (window - output_reserve)),
    int(self._cfg.retain_max_fraction_of_trigger * trigger_tokens),
)
```

**3.1.2 新增 `SurfaceOutcome` 与 `_skip()`**

```python
@dataclass
class SurfaceOutcome:
    status: Literal["committed", "reused", "skipped", "conflict"]
    reason: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def ok(self) -> bool: return self.status in ("committed", "reused")
    def layer(self) -> dict[str, Any]: return {"status": self.status, "reason": self.reason, **self.detail}
```

`_persist_compaction_surface` 返回 `SurfaceOutcome`；七个退出点统一：

```python
if not self._cfg.persist_surface:              return self._skip("disabled", result)
if capability is None or not session_id:       return self._skip("no_capability", result)
if not summary and not self._cfg.minimal_checkpoint:
                                               return self._skip("no_summary", result)
if cutoff is None:                             return self._skip("no_cutoff", result)
...
def _skip(self, reason: str, result: CompactionResult, **detail) -> SurfaceOutcome:
    LOGGER.info("surface 未提交：%s %s", reason, detail)
    outcome = SurfaceOutcome("skipped", reason, detail)
    result.layers["surface"] = outcome.layer()
    return outcome
```

**3.1.3 `compact()` 顺序调整**

```python
candidate = self._build_compacted_result(...)      # 由现有 1513 段抽出，纯构造
outcome = await self._persist_compaction_surface(..., result=candidate, mode=self._cfg.persist_surface_mode)
if outcome.ok():
    self._observe_surface(req, estimate_tokens=after, deployment=deployment)
    candidate.layers["surface"] = outcome.layer()
    return candidate
# L2/L3：不裁剪
self._observe_surface(req, estimate_tokens=before, deployment=deployment)
return CompactionResult(
    request=req, dropped=[], kept_items=len(req.items),
    estimated_tokens_before=before, estimated_tokens_after=before,
    context_window=window, context_window_source=window_source, trigger=trigger,
    layers={**layers, "surface": outcome.layer(), "applied": False},
)
```

`best_effort` 模式下保持旧行为（失败仍裁剪），`strict` 走上面的新语义——灰度期按会话切。

**3.1.4 anchors 三级回退（`:1634-1639`）**

```python
for key in ("objective_seq", "last_user_seq"):
    anchors.setdefault(key, previous_anchors.get(key))
if not anchors.get("objective_seq"):
    anchors["objective_seq"] = anchors.get("last_user_seq") or int(material_from)
```

**3.1.5 facts 逐条校验（`:1690`）**

```python
errors = validate_evidence(new_facts, ...)          # 改成返回 [{index, fact_id, reason}]
bad = {e["fact_id"] for e in errors}
facts = [f for f in new_facts if f.get("id") not in bad]
if bad:
    result.layers["facts_dropped"] = sorted(bad)[:8]
# 不再 return；facts 为空也允许落库（summary 是主体）
```

**3.1.6 CAS 处理（`:1726`）**

```python
committed = capability.commit(..., expected_revision=previous_revision)
if committed is None:
    surface = capability.surface(session_id)
    if surface and int(surface["material_through_seq"]) >= cutoff:
        return SurfaceOutcome("reused", "covered_by_peer", {"through": surface["material_through_seq"]})
    committed = capability.commit(..., expected_revision=int(surface["revision"]) if surface else None)
    if committed is None:
        return SurfaceOutcome("conflict", "cas_retry_failed")
```

**3.1.7 最小 checkpoint（L1）**

复用现有 checkpoint 渲染：`facts` 段 + `next_step`（取 todo 第一个未完成项；无 todo 时取上一代
checkpoint 的 `next_step`）+ 上一代摘要（若有则整段保留，标 `<carried-over>`）。
`quality=minimal` 写进 `facts_json` 之外的层数据，不改表结构。

### 3.2 `plugins/api_v1/portico_api_v1.py`（事件）

`_on_context_compacted`（`:7768`）已有 `surface` 透传，补两件事：

1. `context.compacted` 的 `surface` 字段固定包含 `{status, reason, revision, through, quality, facts_dropped}`；
2. 新增 `context.compaction.skipped`（`reason` + `applied=false`）与
   `context.compaction.full_recompress`（`estimated_before > 0.5×window` 且 compacted 时一条），
   用于线上回归观测。

### 3.3 `plugins/api_v1/portico_api_v1_store.py`

不改 SQL。`commit_context_checkpoint` 已返回 `revision/material_through_seq/...`（`:2385`），够用。

### 3.4 `src/portico/kernel/pipeline.py`（收口，随 patch 4）

`_budget_gate`（`:1017` 附近）的报告增加一项「本轮产物」：`write/edit/apply_patch` 的文件数；
为 0 时在收口文案里写明「本轮只有取证，没有产出文件」。不改收口条件，只改报告与事件。

### 3.5 配置（patch 4，纯配置）

```yaml
# config/models.yaml —— 删掉这行（对 1M 模型它等于用 6 万窗口管理 100 万）
# volcengine/deepseek-v4-1-flash-261017:
#   compaction_window: 131072

# 灰度期显式登记退化点
model_caps:
  volcengine/deepseek-v4-1-flash-261017:
    degradation_token: 150000
```

```yaml
# config/portico.yaml
plugins:
  context.compaction:
    config:
      persist_surface_mode: strict      # 先在一个会话开，观察 1 天
      retain_ratio: 0.16
      retain_max_fraction_of_trigger: 0.4
```

数值结果（W=1,048,576、O=393,216）：

- 触发点 `min(D=150k, 0.75W=786k)` = **150,000**（估算≈真实，校准修好后）
- 保留预算 `min(0.16×(W−O)=104,858, 0.4×150k=60,000)` = **60,000**
- 压后目标 ≈ 60,000 + 固定开销 ≈ 64,000；一个读代码周期（约 60k）刚好装在保留区里

## 4. 兼容与迁移

- **无 schema 变更**；旧版本 `context_surface` 读路径能读新行，回滚安全。
- **已有 0 行**的会话不需要回填：下一次压缩自然写入；若会话已 paused，保持现状即可。
- `best_effort` 默认值保证：不切开关时行为与 0.1.158 完全一致（除日志与事件字段）。
- `reset` 路径（`break_chain`、`_backfill_legacy_surface`）不动——那边有独立事务与测试。

## 5. 测试计划

**单测（沿用现有文件，先写红）**

| 文件 | 用例 |
|---|---|
| `tests/plugins/context_compaction/test_context_compaction_p2.py` | ① 摘要空 → L1 最小 checkpoint，`committed/quality=minimal`；② 无 `objective_seq` → 回退落库；③ facts 一条坏 → 其余入库 + `facts_dropped`；④ commit 抛错（strict）→ 请求未裁剪、`skipped/error`；⑤ `best_effort` 下行为与旧版一致 |
| `tests/kernel/test_context_surface.py` | ⑥ CAS 冲突且对方已覆盖 → `reused`；⑦ CAS 冲突未覆盖 → 重试一次成功 |
| `tests/plugins/api_v1/test_api_v1_context_surface.py` | ⑧ 第一轮落库后，第二轮起手 `compacted=false` 且 `material_from` 承接；⑨ `full_recompress` 事件只在 >0.5W 时出现 |

**回归**：`pytest -q`、`ruff check src plugins tests`（按 AGENTS.md；前端未改不跑 tsc/E2E）。

**线上复跑实验**（发布后必做，脚本沿用今天的 DSH 对照）：

1. 新建会话，提示词原样「基于特性开发文档，进行下一步开发」；
2. 记录首写时间、压缩次数、`surface.status` 分布、filler 率；
3. 达标：首写 ≤ 10 分钟、首写前压缩 ≤ 1 次、`surface.status=committed` 全绿。

## 6. 灰度与发布顺序

| 阶段 | 内容 | 观察 | 回滚 |
|---|---|---|---|
| patch 1 | 只加观测：7 个分支 reason + `surface` 字段 + skipped 事件（不改行为） | 线上 reason 分布（验证是不是 `objective_seq`/`cutoff`） | 无风险，可直接回滚 |
| patch 2 | L1/L2/L3 兜底 + 「先落库后裁剪」（`strict` 默认关） | 单会话开 `strict`：落库率、重读、首写 | 关 `strict` |
| patch 3 | 保留预算改 token（`retain_ratio`），关闭旧 `keep_recent_items` 行为 | 压缩频率、压后上下文大小 | 配回 `retain_tokens: null` + 旧路径 |
| patch 4 | 阈值/窗口配置（D=150k、删 131072） | 首写、filler 率、每轮 token、成本 | 改回 `degradation_token: 85000` 一行 |

每阶段至少观察 24 小时；patch 4 与 patch 2/3 之间建议隔一天，避免归因混淆。

## 7. 观测与告警

新增事件字段：`surface.status/reason/revision/through/quality/facts_dropped`、
`applied`、`full_recompress`。

建议告警（任一触发即回滚 patch 4）：

- `filler_rounds/rounds` 比灰度前基线上升 > 50%；
- `首写轮次` p50 > 60；
- `surface.status != committed` 的比例 > 5%；
- `full_recompress` > 0；
- 每 tab 成本上升 > 30%。

## 8. 风险与取舍

| 风险 | 说明 | 缓解 |
|---|---|---|
| 落库严格化让「压不动」变得可见 | 以前失败也照裁，现在失败不裁 → 上下文可能短暂超阈值 | 连续 2 次 L2/L3 时降级为 `best_effort` 并记事件，避免卡死 |
| 最小 checkpoint 质量差 | 没有摘要时 facts 可能过时 | `quality=minimal` 标记 + 下一轮正常压缩会替换 |
| 抬高 D 进入抖动区 | 历史证据：flash 在 40–110k 就抖 | filler 护栏（已有）+ T4 降级 + 灰度门禁 |
| 保留预算变大导致压后仍紧 | 60k 保留 + 150k 触发仍有 90k 余量 | 余量 < 20% 时提前告警 |

## 9. 工期与拆分

| 补丁 | 内容 | 规模 | 依赖 |
|---|---|---|---|
| 1 | 观测（reason + 事件字段） | ~50 行 | 无 |
| 2 | 事务顺序 + L1/L2/L3 + 兜底 | ~150 行 + 5 用例 | 1 |
| 3 | 保留预算（token） | ~60 行 + 3 用例 | 2 |
| 4 | 配置（D/窗口/开关） | 0 行代码 | 2、3 |

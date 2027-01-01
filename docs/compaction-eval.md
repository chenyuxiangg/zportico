# 压缩评估与调试：怎么衡量「压得对不对」

> 代码：`src/portico/kernel/compaction_eval.py`（纯函数 + 指标）、
> `scripts/compaction-eval.py`（CLI）。设计稿见 `context-management-refactor.html`（v0.4）
> 与 `context-surface-p2.md`。

压缩的收益是省 token，代价是「模型失去上下文里的东西」。所以评估不能只看
「压了几次」，要同时看**省了多少**和**丢了什么、丢的东西有没有被用回来**。

这个工具用真实会话语料离线重放一轮请求：不调模型、不写库，按「每一轮模型
调用之前」的节奏判断要不要压，然后给出效率、存活、代价、形态四类指标。同一份
语料 + 同一份配置永远得到同一份结果，所以它既能诊断，也能当回归门禁。

P2 起默认按**退化点 D** 归一（T1/T2 + `target`/`degrade`）；`legacy_ratio_mode=True`
可逐字复现旧的 0.75/0.6/0.85 比例公式，用于 A/B 与回滚验证。

```bash
PYTHONPATH=src .venv/bin/python scripts/compaction-eval.py \
    --db /tmp/api_v1.db --turn sess_x:req_y
```

## 一、阈值怎么算（P2）

| 参数 | 默认 | 说明 |
|---|---|---|
| `degradation_token`（D） | `85,000` | flash 的退化点；`None` = 未标定，回退 `min(0.6×window, 120,000)` |
| `pressure` | `0.75` | D 归一模式下只做 T2 的窗口兜底比例 |
| `target_of_d` | `0.30` | `target = clamp(0.30D, fixed+8,000, 0.5D)` |
| `degrade_of_d` | `0.20` | `degrade = clamp(0.20D, fixed+4,000, target)` |
| `min_available_tokens` | `8,000` | target 至少给 pins + 近端窗口留的预算 |
| `degrade_min_available_tokens` | `4,000` | T4 压到 degrade 时至少保留的可用预算 |
| `target_cap_tokens` | `150,000` | target 绝对上限，且必须 `< trigger` |
| `legacy_ratio_mode` | `False` | `True` = 强制复现旧 0.6/0.85；窗口 `<64K` 自动走旧公式 |

公式：

```text
trigger = min(D, 0.75×W)                     # T1 退化点 / T2 窗口兜底
target  = clamp(0.30×D, fixed+8,000, 0.5×D)  # 且 target < trigger
degrade = clamp(0.20×D, fixed+4,000, target) # T4 用；评估器暂无 filler 信号
fixed   = system/tools 估算 + 4,000 checkpoint 上限 + anchors
available = target − fixed
pin      = available × 0.25（编辑密集 0.40）
近端窗口 = available − pin                    # 两者之和 == available
同 turn 重压线 = trigger                      # 不再有 0.85×W
```

`EvalConfig` 里 `fixed_system_tokens` / `checkpoint_tokens` / `anchor_tokens`
可以拼出固定开销：模拟器没有 system 块时默认只算 4,000 checkpoint；做
「fixed 22k」的稳态对照时设 `fixed_system_tokens=18_000`（18k+4k=22k），
此时 target≈30k、degrade≈26k、available=8k。

窗口 `<64K` 时 `fixed` 与窗口同量级，按 D 归一会算出负数，自动退回
`pressure` / `target` 比例公式；`legacy_ratio_mode=True` 可在大窗口上也强制旧公式。

## 二、指标怎么读

### 效率（压得值不值）

| 指标 | 含义 | 经验线 |
|---|---|---|
| `压缩` | 这一轮压了几次 | > 8 次只作诊断；主门禁看间隔 |
| `每N轮` / `间隔` | 平均/中位多少轮压一次 | ≥22 轮（p50 2.5k/轮）；p50 更低时按 `22×2500/p50` 收紧 |
| `压后/目标` | 每代 `tokens_after / target` | ≤1.1×；>1.1 说明 target 没压到或 fixed/锚点挤占预算 |
| `保留token` | 每次压完留下多少 | 与 target 同量级才算压到位 |

`压后/目标` 的离线口径：P2 的 target 含 fixed 开销，而离线 token 只算条目，
所以分子加上 `fixed_tokens`；旧比例模式的 target 本来就不含 fixed，保持旧口径。

### 存活（丢掉的东西是不是正好要用的）

| 指标 | 含义 | 经验线 |
|---|---|---|
| `热存活` | 每次压缩时，「正在改的文件」最新一次读取还在不在 | < 90% 要查钉住预算 |
| `编辑原文` | 每次 `edit` 调用时，目标文件是否还有读结果在上下文里 | < 90% 说明模型只能重读/改用补丁 |
| `目标` | 首条用户消息（任务锚点）是否一直在 | 必须 100% |
| `近60步` | 最近 60 个工具步内的结果活下来多少 | < 80% 模型会重读刚看过的内容 |

### 结构性正确性（P2 新增）

| 指标 | 含义 | 门禁 |
|---|---|---|
| `material range` | 每代摘要原料是 `material_from = prev.through + 1` 的连续增量 | 100% |
| `同 turn 重压` | 同一 turn 内第二次及以后压缩的次数 | 只诊断；重压线必须是 trigger |
| `facts 证据可核对率` | facts 的 seq/区间/引文可核对比例 | 100%；评估器没有 facts 时为 **n/a** |

评估器仍用 `decision-ledger` 模拟 checkpoint，不生成 facts，因此
`facts_evidence_rate` 恒为 `null`，报告里写 `—（评估器不生成 facts，保持 n/a）`。
schema（seq 存在、evidence range、quote/support 校验）由插件侧用例覆盖。

### 代价（压缩逼出了多少返工）

| 指标 | 含义 | 经验线 |
|---|---|---|
| `重读` | 被压掉的读取之后，同路径又被读了几次 | > 5 次值得优化 |
| `原文缺失致编辑失败` | `edit` 失败、且目标文件的原文已被压走 | 出现即问题（该用 apply_patch 或加钉住） |

### 形态（任务推进得顺不顺）

| 指标 | 含义 | 经验线 |
|---|---|---|
| `首写` | 第几轮第一次 `edit/write/apply_patch` | 有压缩还 > 60 轮＝取证过长 |
| `重复读` | 同一 `(path, offset, limit)` 被读多次的比例 | > 30% 说明读去重/小窗口没生效 |
| `工具结果中位` | 单条工具结果的字符数中位数 | 2,000+ 说明大段倾倒 |

## 三、三种用法

### 1. 单轮体检（定位问题）

```bash
scripts/compaction-eval.py --db api_v1.db --turn sess_x:req_y --variant heat -v
```

输出关键指标、压缩时间线（每代 material range、丢多少、钉住几条、热目标是否
丢失、压后 token/target）、结论（哪些指标越线、先查什么）。

### 2. A/B：旧 0.6/0.85 vs D 归一

CLI 内置 `legacy` 对照组（`legacy_ratio_mode=True`）：

```bash
scripts/compaction-eval.py --db api_v1.db --turn sess_x:req_y \
    --variant legacy --variant heat
```

Python API 直接给出并排指标与差值：

```python
from portico.kernel.compaction_eval import ab_compare, render_ab

print(render_ab(items))          # 人读表：触发线/压缩次数/间隔/首压/压后比例/门禁失败
payload = ab_compare(items)      # 机器可读：legacy / d_norm / delta
```

其他内置组：`heat`（D 归一默认）、`heat-pin40`（钉住 40%）、`no-prune`、
`no-dedup`、`no-ledger`、`tail`（旧版只保最近窗口，强制 legacy 预算）。
窗口 <64K 时两侧都会自动走旧公式，A/B 要在 ≥64K 的窗口上做才有意义。

### 3. 批量回归门禁（防止改坏）

CLI 的 `--strict` 仍保留旧的 5 条判据（压缩 >8、热存活、目标丢失、原文缺失
致编辑失败、被迫重读 >5），代码在 `scripts/compaction-eval.py`；P2 的 §9.2
门禁在评估模块里，供 Python 调用：

```python
from portico.kernel.compaction_eval import gate_failures

failures = gate_failures(metrics)  # 默认 EvalGate，按 §9.2
```

默认门禁（`EvalGate`）：

| 指标 | 门槛 |
|---|---|
| 压缩间隔 | ≥22 轮（p50 2.5k；p50 不同按 `22×2500/p50` 收紧） |
| 压后 token/target | ≤1.1× |
| material range 正确率 | 100% |
| facts 证据可核对率 | 100%（评估器无 facts 时跳过） |
| 目标锚点存活 | 100% |
| 热存活 / 编辑原文 | ≥90% |
| 近 60 步存活 | ≥80% |
| 重读 / 原文缺失致 edit 失败 | ≤5 / =0 |
| 压缩次数 | ≤8（旧诊断线，保留） |

阈值可覆盖：`gate_failures(metrics, gate=EvalGate(min_rounds_per_compaction=30))`。
`--strict` 尚未接到新门禁（只改了评估模块，未改 CLI），需要 CI 用新门禁时请
用 Python API 或后续把 `_strict_failures` 换成 `gate_failures`。

### 4. 机器可读

`--json` 输出每轮、每个对照组的全部指标与汇总，供脚本做趋势图。新增字段：
`material_range_rate`、`min/median_compaction_interval`、
`same_turn_recompactions`、`trigger_counts`、`max_kept_ratio`、
`kept_ratio_violations`、`facts_evidence_rate`（`null` = n/a）、
`anchored_rate`、`budget_warnings`。

## 四、基线：两次真实事故的形状（旧比例公式）

| 语料 | 轮数 | 压缩 | 首写 | 热存活 | 编辑原文 | 重读 |
|---|---|---|---|---|---|---|
| `sess_ebc…`（342 轮只读） | 342 | 11 | 从未 | 100% | —（无 edit） | 30 |
| `sess_a615…`（40 轮取证后被旧熔断收口） | 40 | 0 | 从未 | — | — | 0 |

读法（这两行是旧公式下测的，用于回滚对照；D 归一要在同一语料上重跑）：

- 342 轮那次的形状是「压缩多、重读多、**一次都没写**」——这正是要拦的形状；
- 40 轮那次一次压缩都没有，说明它根本不是「压缩病」，旧熔断收口是误杀；
- 两个 turn 都没有 `edit`，所以「编辑原文」这一列是 `—`；要看这一列，得挑
  真正改过代码的轮次。

## 五、局限（别拿它当线上真相）

1. **没有模型摘要/facts**：线上 checkpoint 里还有 `<compacted-summary>` 与
   `<facts>`，离线只生成账本与句柄。所以「存活」指标是**下界**，且
   `facts_evidence_rate` 只能报 n/a。
2. **T4 不模拟**：评估器没有 `filler` 信号，`degrade` 只按公式算出来并报预算，
   不会真的触发退化升级。
3. **anchored 校准默认关**：离线没有厂商 usage，默认直接用估算值；打开
   `anchored_calibration=True` 后按 `observed_prev + Δestimate` 模拟，
   `observed_estimate_ratio` 可模拟估高/估低。
4. **轮数是近似**：按「`function_call` 出现在结果/消息之后」切轮；并行调用算一轮。
5. **bash 目标解析有限**：只认 `sed -n A,Bp FILE`、`sed -n Np FILE` 和「命令里
   唯一路径」。`grep -rn` 这类跨文件检索通常解析不出目标，会被算作「无热目标」。
6. **压缩时机按 token 估算**：线上还会用厂商回报的真实输入 token 校准，离线没有，
   所以压缩次数与线上不完全一致（对照实验仍可信）。

## 六、拿到指标后改什么

| 症状 | 先动 |
|---|---|
| 压后/target >1.1 | `target_of_d`、`fixed_system_tokens` / facts/anchors 开销、钉住预算 |
| 压缩间隔 <22 轮 | 单轮工具结果体积、`target_of_d`（压得更低）、D 是否设对 |
| 热存活 / 编辑原文低 | `pin_ratio`、`edit_dense_pin_ratio`、`min_available_tokens` |
| material range <100% | 增量原料边界（`prev.through` 之后才进摘要）、别整段重摘 |
| 重读多、原文缺失致编辑失败 | `apply_patch` 引导、读去重、钉住预算 |
| 目标存活 <100% | 锚点逻辑（首条用户消息必须逐字保留） |
| 首写很晚但压缩不多 | 不是压缩问题，看任务拆分与提示词 |

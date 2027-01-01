"""压缩方案评估：用真实会话语料离线衡量「压得对不对」。

只用内核已有的纯函数（热度 / 选择 / 去重 / 账本 / token 估算）重放一轮请求的
条目序列，按「每一轮模型调用之前」的节奏判断要不要压，然后统计四类指标：

- **效率**：压了几次、每次留多少 token、平均多少轮压一次；
- **存活**：热目标（正在改的文件）的原文、用户目标、「刚读过的结果」在压缩后
  还在不在；
- **代价**：压缩之后被迫重读多少次、编辑失败里有多少次是「原文被压走了」；
- **形态**：第几轮才第一次写文件、重复读比例、单轮工具结果体积。

不调模型、不写库、结果确定：同一份语料 + 同一份配置永远得到同一份报告，
所以它既能当诊断工具，也能当回归门禁（CLI 的 `--strict` 非零退出）。

局限：离线重放没有模型摘要这一层（`<compacted-summary>`），账本与句柄仍按真实
规则生成；因此「存活」指标是**下界**——线上有摘要，只会比这里更好。
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from .compaction import estimate_item_tokens, select_keep_set, select_keep_slice
from .heat import (
    HeatConfig,
    build_ledger,
    compute_heat,
    dedup_repeated_reads,
    pin_indexes,
    tool_target,
)
from .types import ContentPart, Item

#: 默认上下文窗口：线上 flash 型号的保守压缩窗口（与插件 fallback 一致）。
DEFAULT_WINDOW = 131_072

#: flash 的默认退化点 D（token，输入口径）；未标定型号回退
#: `min(0.6×window, 120,000)`，与 `model_caps` / 插件一致。
DEFAULT_DEGRADATION_TOKEN = 85_000
FALLBACK_DEGRADATION_RATIO = 0.6
FALLBACK_DEGRADATION_CAP = 120_000

#: 窗口小于该值时 fixed 开销与窗口同量级，按 D 归一会算出负数，退回旧比例公式。
SMALL_WINDOW = 64_000

#: 新建 checkpoint 的固定开销上限（与插件 `_CHECKPOINT_FIXED_TOKENS` 一致）。
CHECKPOINT_FIXED_TOKENS = 4_000

#: 旧版同 turn 复用线：`0.85×W` 只用于复现旧行为，默认实现不再使用（评审 B2）。
LEGACY_RECOMPACT_RATIO = 0.85

#: 压后 token / target 的门禁上限（方案 §9.2）。
MAX_KEPT_TOKEN_RATIO = 1.1


@dataclass
class EvalConfig:
    """一份待评估的压缩策略参数（对齐 context.compaction 的配置）。"""

    name: str = "heat"
    window: int = DEFAULT_WINDOW
    #: 旧比例公式的触发线（窗口比例）；D 归一模式下只作为 T2 的窗口兜底比例。
    pressure: float = 0.75
    #: 旧比例公式的压后目标（窗口比例）；D 归一模式下不再参与预算。
    target: float = 0.60
    #: 近端窗口保留的条目数。
    keep_recent: int = 8
    #: 钉住预算（占窗口比例）。
    pin_ratio: float = 0.25
    #: 编辑密集时的钉住预算与判定门槛（0 表示不启用自适应）。
    edit_dense_pin_ratio: float = 0.40
    edit_dense_min_edits: int = 3
    #: 是否启用热度分层（False = 旧版「只保最近窗口」）。
    heat: bool = True
    tau: int = 8
    #: 同区间重复读折叠。
    dedup: bool = True
    #: 工具结果超长先剪头尾（None = 不剪）。
    prune_threshold_chars: int | None = 8192
    pruner_head: int = 4096
    pruner_tail: int = 1024
    #: 是否生成决策账本（进 checkpoint）。
    ledger: bool = True

    # ---- P2：按退化点 D 归一 ----
    #: 退化点 D（token）。默认 flash 的 85,000；None = 未标定，
    #: 按 min(0.6×window, 120,000) 回退。
    degradation_token: int | None = DEFAULT_DEGRADATION_TOKEN
    #: target = clamp(target_of_d×D, fixed+min_available, 0.5×D)。
    target_of_d: float = 0.30
    #: degrade = clamp(degrade_of_d×D, fixed+degrade_min_available, target)。
    degrade_of_d: float = 0.20
    #: target 至少给 pins + 近端窗口留的可用预算。
    min_available_tokens: int = 8_000
    #: T4 压到 degrade 时至少保留的可用预算。
    degrade_min_available_tokens: int = 4_000
    #: target 的绝对上限（还必须 < trigger）。
    target_cap_tokens: int = 150_000
    #: True = 强制复现旧 0.6/0.85 比例公式（A/B 用）；窗口 <64K 自动走旧公式。
    legacy_ratio_mode: bool = False
    #: 固定开销里的 system + tools 估算（离线模拟器没有 system 块，默认 0）。
    fixed_system_tokens: int = 0
    #: 固定开销里的 checkpoint 上限；默认按 4,000 估，避免压完目标漂移。
    checkpoint_tokens: int = CHECKPOINT_FIXED_TOKENS
    #: 固定开销里的目标锚点（首条用户消息 + 最近用户指令）估算。
    anchor_tokens: int = 0
    #: 是否模拟 anchored 校准；False 直接用估算值（离线没有厂商 usage）。
    anchored_calibration: bool = False
    #: anchored 模式里「厂商回报 = 估算 × ratio」，用于模拟估高/估低。
    observed_estimate_ratio: float = 1.0

    def label(self) -> str:
        return self.name

    # ---- 阈值推导（与 plugins/context_compaction 的 P2 公式对齐）----
    def legacy_thresholds(self) -> bool:
        """是否走旧比例公式：显式 legacy 模式，或窗口 <64K 的自动回退。"""
        return self.legacy_ratio_mode or self.window < SMALL_WINDOW

    def fixed_tokens(self) -> int:
        """新建 checkpoint 的固定开销：system/tools + checkpoint + anchors。"""
        return (
            max(0, self.fixed_system_tokens)
            + max(0, self.checkpoint_tokens)
            + max(0, self.anchor_tokens)
        )

    def degradation(self) -> tuple[int, str]:
        """退化点 D 与来源：显式配置 > 未标定回退 `min(0.6W, 120k)`。"""
        if self.degradation_token:
            return int(self.degradation_token), "config"
        return (
            min(int(self.window * FALLBACK_DEGRADATION_RATIO), FALLBACK_DEGRADATION_CAP),
            "fallback",
        )

    def trigger(self) -> tuple[int, str, str]:
        """触发线与来源 `(token, T1/T2/legacy, D 来源)`。

        T1：`calibrated ≥ D`；T2：`calibrated ≥ 0.75×W`，仅在 `0.75W < D` 时
        先触发，所以实际触发线是 `min(D, 0.75W)`。同 turn 重压线就是这条线。
        """
        if self.legacy_thresholds():
            return max(1, int(self.window * self.pressure)), "legacy", "legacy"
        d, d_source = self.degradation()
        t2 = max(1, int(self.window * self.pressure))
        if d <= t2:
            return max(1, d), "T1", d_source
        return t2, "T2", d_source

    def target_tokens(
        self, trigger_tokens: int | None = None
    ) -> tuple[int, int, int, list[str]]:
        """推导 `(target, degrade, available, 告警)`。

        `available = target − fixed`，pins 从 available 里切；degrade 只用于
        §6.1 的 T4（评估器没有 filler 信号，暂不模拟，只报预算）。
        """
        if self.legacy_thresholds():
            total = max(1, int(self.window * self.target))
            # 旧口径的钉住预算在 target 之外，available 直接等于 target。
            return total, total, total, []

        warnings: list[str] = []
        d, _source = self.degradation()
        if trigger_tokens is None:
            trigger_tokens = self.trigger()[0]
        fixed = self.fixed_tokens()
        high = min(int(d * 0.5), max(1, self.target_cap_tokens), max(1, trigger_tokens - 1))
        low = max(int(d * self.target_of_d), fixed + self.min_available_tokens)
        target = max(1, min(low, high))
        if low > high:
            warnings.append(
                "target 下界超过 0.5D/trigger：固定开销过大，需减少 facts/anchors"
            )
        available = max(1, target - fixed)
        degrade_low = max(
            int(d * self.degrade_of_d), fixed + self.degrade_min_available_tokens
        )
        degrade = max(1, min(degrade_low, target))
        if fixed + self.degrade_min_available_tokens >= target:
            degrade = target
            warnings.append("fixed+degrade_min 已吃掉 target：T4 没有下调空间，不执行")
        return target, degrade, available, warnings

    def legacy_budget(self, edit_dense: bool, pin_ratio: float) -> tuple[int, int, int]:
        """旧比例预算 `(近端预算, 钉住预算, 名义 target)`，逐字复现旧实现。"""
        ratio = (
            max(0.30, LEGACY_RECOMPACT_RATIO - pin_ratio)
            if edit_dense
            else self.target
        )
        budget = max(1, int(self.window * ratio))
        pin_budget = max(1, int(self.window * pin_ratio)) if self.heat else 0
        return budget, pin_budget, budget


@dataclass
class CompactionEvent:
    """一次压缩的现场记录。"""

    round: int
    dropped: int
    kept: int
    pins: int
    dedup: int
    tokens_after: int
    hot_kept: bool
    objective_kept: bool
    edit_dense: bool
    # ---- P2 新增：每代 material range / 触发 / 预算 ----
    generation: int = 0
    #: 距上一次压缩（或 turn 开始）隔了多少轮；同 turn 重压间隔。
    interval_rounds: int = 0
    trigger_tokens: int = 0
    #: T1（退化点）/ T2（窗口兜底）/ legacy（旧比例）。
    trigger_source: str = ""
    calibrated_tokens: int = 0
    target_tokens: int = 0
    degrade_tokens: int = 0
    fixed_tokens: int = 0
    available_tokens: int = 0
    #: 钉住预算与近端窗口预算；P2 下两者之和 == available。
    pin_budget_tokens: int = 0
    recent_budget_tokens: int = 0
    #: 压后 token / target；>1.1 视为没压到位。
    kept_ratio: float = 0.0
    #: 这一代摘要原料的起止 seq（含）；`from = prev.through + 1` 才算正确。
    material_from_seq: int = 0
    material_through_seq: int = 0
    material_range_ok: bool = True


@dataclass
class TurnMetrics:
    """一轮请求的评估结果。"""

    rounds: int = 0
    compactions: int = 0
    first_write_round: int | None = None
    writes: int = 0
    reads: int = 0
    duplicate_reads: int = 0
    tool_result_chars: list[int] = field(default_factory=list)
    hot_checks: int = 0
    hot_kept: int = 0
    objective_checks: int = 0
    objective_kept: int = 0
    recent_checks: int = 0
    recent_kept: int = 0
    edit_target_checks: int = 0
    edit_target_kept: int = 0
    pins_total: int = 0
    dedup_total: int = 0
    kept_tokens: list[int] = field(default_factory=list)
    rereads_after_compaction: int = 0
    edit_calls: int = 0
    edit_failures: int = 0
    edit_failures_without_source: int = 0
    decision_calls: int = 0
    timeline: list[CompactionEvent] = field(default_factory=list)
    # ---- P2 新增：每代 range / 同 turn 间隔 / 压后比例 / facts 证据 ----
    #: 每轮新增条目（含调用与结果）的 token 估算；用于按 p50 收紧压缩间隔门禁。
    round_tokens: list[int] = field(default_factory=list)
    material_range_checks: int = 0
    material_range_ok: int = 0
    same_turn_intervals: list[int] = field(default_factory=list)
    trigger_counts: dict[str, int] = field(default_factory=dict)
    budget_warnings: list[str] = field(default_factory=list)
    #: anchored 校准的轮数与其中真正走 anchored 的轮数。
    calibrated_checks: int = 0
    anchored_checks: int = 0
    #: facts 证据可核对率；评估器不生成 facts 时为 0 次检查（对外报 n/a）。
    facts_evidence_checks: int = 0
    facts_evidence_ok: int = 0
    #: 上一代 material 的最后一个 seq（内部对账用，不对外）。
    last_material_through: int = -1

    # ---- 派生指标 ----
    @property
    def hot_rate(self) -> float:
        return self.hot_kept / self.hot_checks if self.hot_checks else 1.0

    @property
    def objective_rate(self) -> float:
        return self.objective_kept / self.objective_checks if self.objective_checks else 1.0

    @property
    def recent_rate(self) -> float:
        return self.recent_kept / self.recent_checks if self.recent_checks else 1.0

    @property
    def edit_target_rate(self) -> float:
        return self.edit_target_kept / self.edit_target_checks if self.edit_target_checks else 1.0

    @property
    def duplicate_rate(self) -> float:
        return self.duplicate_reads / self.reads if self.reads else 0.0

    @property
    def result_chars_median(self) -> int:
        return int(statistics.median(self.tool_result_chars)) if self.tool_result_chars else 0

    @property
    def rounds_per_compaction(self) -> float:
        return self.rounds / self.compactions if self.compactions else 0.0

    @property
    def avg_kept_tokens(self) -> int:
        return int(sum(self.kept_tokens) / len(self.kept_tokens)) if self.kept_tokens else 0

    @property
    def p50_round_tokens(self) -> int:
        """每轮新增 token 的中位数；门禁按 2.5k/轮 基准换算压缩间隔。"""
        return int(statistics.median(self.round_tokens)) if self.round_tokens else 0

    @property
    def material_range_rate(self) -> float:
        """每代 material_from = prev.through + 1 的比例；没有压缩时视为通过。"""
        return (
            self.material_range_ok / self.material_range_checks
            if self.material_range_checks
            else 1.0
        )

    @property
    def min_compaction_interval(self) -> int:
        return min(self.same_turn_intervals) if self.same_turn_intervals else 0

    @property
    def median_compaction_interval(self) -> int:
        return (
            int(statistics.median(self.same_turn_intervals))
            if self.same_turn_intervals
            else 0
        )

    @property
    def same_turn_recompactions(self) -> int:
        """同一 turn 内第二次及以后的重压次数（触发次数 = compactions）。"""
        return max(0, self.compactions - 1)

    @property
    def kept_ratios(self) -> list[float]:
        return [event.kept_ratio for event in self.timeline if event.target_tokens > 0]

    @property
    def max_kept_ratio(self) -> float:
        return max(self.kept_ratios, default=0.0)

    @property
    def median_kept_ratio(self) -> float:
        return round(statistics.median(self.kept_ratios), 4) if self.kept_ratios else 0.0

    @property
    def kept_ratio_violations(self) -> int:
        return sum(1 for ratio in self.kept_ratios if ratio > MAX_KEPT_TOKEN_RATIO)

    @property
    def facts_evidence_rate(self) -> float | None:
        """facts 证据可核对率；评估器没有 facts，返回 None（报告里写 n/a）。"""
        if not self.facts_evidence_checks:
            return None
        return self.facts_evidence_ok / self.facts_evidence_checks

    def to_dict(self) -> dict[str, Any]:
        return {
            "rounds": self.rounds,
            "compactions": self.compactions,
            "rounds_per_compaction": round(self.rounds_per_compaction, 2),
            "first_write_round": self.first_write_round,
            "writes": self.writes,
            "reads": self.reads,
            "duplicate_reads": self.duplicate_reads,
            "duplicate_rate": round(self.duplicate_rate, 3),
            "result_chars_median": self.result_chars_median,
            "hot_rate": round(self.hot_rate, 3),
            "hot_checks": self.hot_checks,
            "recent_rate": round(self.recent_rate, 3),
            "recent_checks": self.recent_checks,
            "edit_target_rate": round(self.edit_target_rate, 3),
            "edit_target_checks": self.edit_target_checks,
            "objective_rate": round(self.objective_rate, 3),
            "objective_checks": self.objective_checks,
            "pins_total": self.pins_total,
            "dedup_total": self.dedup_total,
            "avg_kept_tokens": self.avg_kept_tokens,
            "rereads_after_compaction": self.rereads_after_compaction,
            "edit_calls": self.edit_calls,
            "edit_failures": self.edit_failures,
            "edit_failures_without_source": self.edit_failures_without_source,
            "decision_calls": self.decision_calls,
            "p50_round_tokens": self.p50_round_tokens,
            "material_range_rate": round(self.material_range_rate, 3),
            "material_range_checks": self.material_range_checks,
            "min_compaction_interval": self.min_compaction_interval,
            "median_compaction_interval": self.median_compaction_interval,
            "same_turn_recompactions": self.same_turn_recompactions,
            "trigger_counts": dict(self.trigger_counts),
            "median_kept_ratio": self.median_kept_ratio,
            "max_kept_ratio": round(self.max_kept_ratio, 4),
            "kept_ratio_violations": self.kept_ratio_violations,
            "facts_evidence_rate": (
                round(self.facts_evidence_rate, 3)
                if self.facts_evidence_rate is not None
                else None
            ),
            "facts_evidence_checks": self.facts_evidence_checks,
            "facts_evidence_note": (
                "评估器不生成 facts（仍用 decision-ledger），该指标为 n/a"
                if self.facts_evidence_rate is None
                else ""
            ),
            "anchored_rate": (
                round(self.anchored_checks / self.calibrated_checks, 3)
                if self.calibrated_checks
                else 0.0
            ),
            "budget_warnings": list(self.budget_warnings),
            "timeline": [event.__dict__ for event in self.timeline],
        }


# ---------------------------------------------------------------- 小工具


def _name(item: Item) -> str:
    return (item.name or "").strip()


def _is_round_start(items: list[Item], index: int) -> bool:
    """新的一轮模型调用开始：`function_call` 之前不是同一批并行调用。"""
    if items[index].type != "function_call":
        return False
    if index == 0:
        return True
    return items[index - 1].type in ("function_call_output", "message")


def _read_key(item: Item) -> tuple[str, int, int] | None:
    """读调用的 (path, offset, limit)，用于重复读统计。"""
    if _name(item) != "read":
        return None
    arguments = item.arguments or {}
    path = str(arguments.get("path") or arguments.get("file_path") or "")
    if not path:
        return None
    try:
        return path, int(arguments.get("offset") or 0), int(arguments.get("limit") or 0)
    except (TypeError, ValueError):
        return None


def _with_text(item: Item, text: str) -> Item:
    return item.model_copy(update={"content": [ContentPart(type="text", text=text)]})


def _shrink(item: Item, cfg: EvalConfig, hot: bool) -> Item:
    """超长工具结果只留头尾（热区豁免），对齐 tool_result_pruner。"""
    if cfg.prune_threshold_chars is None or hot or item.type != "function_call_output":
        return item
    text = item.text()
    if len(text) <= cfg.prune_threshold_chars:
        return item
    head = text[: cfg.pruner_head]
    tail = text[-cfg.pruner_tail :] if cfg.pruner_tail else ""
    return _with_text(item, f"{head}\n[…中间已裁剪…]\n{tail}")


def _hot_path(items: list[Item]) -> str | None:
    """这一轮最该保住的文件：被 edit/write 最多的路径，其次读得最多的。"""
    edits: dict[str, int] = {}
    reads: dict[str, int] = {}
    for item in items:
        if item.type != "function_call":
            continue
        target = tool_target(item.name, item.arguments)
        if target is None:
            continue
        if _name(item) in ("edit", "write", "apply_patch"):
            edits[target.path] = edits.get(target.path, 0) + 1
        elif _name(item) == "read":
            reads[target.path] = reads.get(target.path, 0) + 1
    pool = edits or reads
    return max(pool, key=lambda path: pool[path]) if pool else None


def _latest_result_index(items: list[Item], path: str) -> int | None:
    """上下文里该路径最新一次读取结果的下标。"""
    calls: dict[str, str] = {}
    latest = None
    for index, item in enumerate(items):
        if item.type == "function_call" and item.call_id:
            target = tool_target(item.name, item.arguments)
            if target is not None:
                calls[item.call_id] = target.path
        elif item.type == "function_call_output" and item.call_id:
            if calls.get(item.call_id) == path:
                latest = index
    return latest


def _edit_failed(text: str) -> bool:
    """编辑失败：0 处匹配或匹配多于 1 处。成功文案里没有「匹配」。"""
    return "没有匹配" in text or ("匹配" in text and "处" in text)


def _ledger_for(items: list[Item], previous: str) -> str:
    """离线折叠账本：历史里的 todo_write / record_decision + 上一版账本。"""
    todos: list[dict[str, Any]] = []
    decisions: list[str] = []
    for item in items:
        if item.type != "function_call":
            continue
        arguments = item.arguments or {}
        if _name(item) == "todo_write" and isinstance(arguments.get("todos"), list):
            todos = [entry for entry in arguments["todos"] if isinstance(entry, dict)]
        elif _name(item) == "record_decision":
            text = str(arguments.get("content") or "").strip()
            if text:
                decisions.append(text)
    objective = next(
        (
            item.text().strip()
            for item in items
            if item.type == "message" and item.role == "user" and item.text().strip()
        ),
        "",
    )
    return build_ledger(
        items,
        goal_objective=objective or None,
        todos=todos,
        decisions=decisions,
        previous=previous,
    )


@dataclass
class _CompactionOutcome:
    items: list[Item]
    ledger: str
    dropped_paths: set[str]
    tokens_after: int


def _calibrated_pressure(
    estimate: int,
    previous_estimate: int,
    previous_observed: int,
    cfg: EvalConfig,
    seen_previous: bool,
) -> tuple[int, str]:
    """模拟插件的 anchored 校准；默认不开，直接用估算值。

    `calibrated = observed_prev + (estimate_now − estimate_prev)`。上一轮真实值
    在离线语料里没有，按「回报 = 估算 × observed_estimate_ratio」模拟；刚开
    始没有 observed 时回退 `estimate × 1.1`（与插件一致，宁可早压）。
    """
    if not cfg.anchored_calibration:
        return estimate, "estimate"
    if seen_previous and previous_estimate > 0:
        delta = estimate - previous_estimate
        return max(1, previous_observed + delta), "anchored"
    return max(1, int(estimate * 1.1)), "estimate-margin"

# ---------------------------------------------------------------- 回放


def evaluate(items: list[Item], config: EvalConfig | None = None) -> TurnMetrics:
    """按配置重放一轮请求，返回指标。"""
    cfg = config or EvalConfig()
    metrics = TurnMetrics()
    if not items:
        return metrics

    trigger_tokens, trigger_source, _d_source = cfg.trigger()
    hot_path = _hot_path(items)
    seen_reads: dict[tuple[str, int, int], int] = {}
    dropped_paths: set[str] = set()
    pending_edits: dict[str, str] = {}
    context: list[Item] = []
    ledger = ""
    round_no = 0
    round_added = 0
    context_tokens = 0
    previous_estimate = 0
    previous_observed = 0
    seen_previous = False
    last_compaction_round = 0
    previous_material_through = -1

    for index, item in enumerate(items):
        if _is_round_start(items, index):
            if round_no:
                metrics.round_tokens.append(round_added)
                round_added = 0
                previous_estimate = context_tokens
                previous_observed = int(context_tokens * cfg.observed_estimate_ratio)
                seen_previous = True
            round_no += 1
            metrics.rounds += 1
            estimate = context_tokens
            calibrated, calibration_source = _calibrated_pressure(
                estimate, previous_estimate, previous_observed, cfg, seen_previous
            )
            metrics.calibrated_checks += 1
            if calibration_source == "anchored":
                metrics.anchored_checks += 1
            # 同 turn 重压线就是 trigger：不再有 0.85×W 的滞后线。
            if calibrated >= trigger_tokens:
                material_through = index - 1
                material_from = (
                    0 if previous_material_through < 0 else previous_material_through + 1
                )
                interval = (
                    round_no - last_compaction_round
                    if last_compaction_round
                    else round_no
                )
                outcome = _compact(
                    context,
                    cfg,
                    metrics,
                    round_no,
                    hot_path,
                    ledger,
                    trigger_tokens=trigger_tokens,
                    trigger_source=trigger_source,
                    calibrated_tokens=calibrated,
                    generation=metrics.compactions + 1,
                    interval_rounds=interval,
                    material_from_seq=material_from,
                    material_through_seq=material_through,
                )
                context, ledger = outcome.items, outcome.ledger
                dropped_paths |= outcome.dropped_paths
                context_tokens = outcome.tokens_after
                previous_material_through = material_through
                last_compaction_round = round_no

        if item.type == "function_call":
            name = _name(item)
            if name in ("edit", "write", "apply_patch"):
                metrics.writes += 1
                if metrics.first_write_round is None:
                    metrics.first_write_round = round_no
                if name == "edit":
                    metrics.edit_calls += 1
                    target = tool_target(item.name, item.arguments)
                    if target is not None and item.call_id:
                        pending_edits[item.call_id] = target.path
                        metrics.edit_target_checks += 1
                        if _latest_result_index(context, target.path) is not None:
                            metrics.edit_target_kept += 1
            elif name == "read":
                metrics.reads += 1
                key = _read_key(item)
                if key is not None:
                    seen_reads[key] = seen_reads.get(key, 0) + 1
                    if seen_reads[key] > 1:
                        metrics.duplicate_reads += 1
                    if key[0] in dropped_paths:
                        metrics.rereads_after_compaction += 1
                        dropped_paths.discard(key[0])
            elif name == "record_decision":
                metrics.decision_calls += 1
        elif item.type == "function_call_output":
            metrics.tool_result_chars.append(len(item.text()))
            path = pending_edits.pop(item.call_id or "", None)
            if path is not None and _edit_failed(item.text()):
                metrics.edit_failures += 1
                if path in dropped_paths:
                    metrics.edit_failures_without_source += 1
        context.append(item)
        cost = estimate_item_tokens(item)
        context_tokens += cost
        round_added += cost

    if round_no:
        metrics.round_tokens.append(round_added)

    return metrics


def _compact(
    context: list[Item],
    cfg: EvalConfig,
    metrics: TurnMetrics,
    round_no: int,
    hot_path: str | None,
    previous_ledger: str,
    *,
    trigger_tokens: int,
    trigger_source: str,
    calibrated_tokens: int,
    generation: int,
    interval_rounds: int,
    material_from_seq: int,
    material_through_seq: int,
) -> _CompactionOutcome:
    """复刻插件的一次压缩：剪 → 热 → 钉 → 去重 → 账本 → checkpoint。"""
    heat_cfg = HeatConfig(enabled=cfg.heat, tau_steps=cfg.tau)

    # 先算一遍热度用于「热区豁免」，再裁超长工具结果（下标不变）。
    entries = compute_heat(context, heat_cfg) if cfg.heat else {}
    if cfg.prune_threshold_chars is not None:
        hot_indexes = {
            index for index, entry in entries.items() if entry.heat >= heat_cfg.pin_threshold
        }
        context = [
            _shrink(item, cfg, index in hot_indexes) for index, item in enumerate(context)
        ]
        entries = compute_heat(context, heat_cfg) if cfg.heat else {}

    # 编辑密集：把预算挪给钉住集（与插件同一套规则）。
    edits = sum(
        1 for entry in entries.values() if "edit" in entry.signals or "write" in entry.signals
    )
    edit_dense = bool(
        cfg.heat and cfg.edit_dense_min_edits > 0 and edits >= cfg.edit_dense_min_edits
    )
    pin_ratio = cfg.edit_dense_pin_ratio if edit_dense else cfg.pin_ratio
    fixed_tokens = cfg.fixed_tokens()
    budget_warnings: list[str] = []
    if cfg.legacy_thresholds():
        # 旧比例公式：target 是窗口比例；编辑密集仍按 0.85 总量切分。
        budget, pin_budget, target_tokens = cfg.legacy_budget(edit_dense, pin_ratio)
        degrade_tokens = target_tokens
        # 旧口径的钉住预算在 target 之外，不存在 available 切分。
        available_tokens = target_tokens
    else:
        # P2：target 按 D 归一；钉住集从 target 的 available 里切，不再额外加总。
        target_tokens, degrade_tokens, available_tokens, budget_warnings = (
            cfg.target_tokens(trigger_tokens)
        )
        pin_budget = (
            max(1, int(available_tokens * pin_ratio)) if cfg.heat else 0
        )
        budget = max(1, available_tokens - pin_budget)
    for warning in budget_warnings:
        if warning not in metrics.budget_warnings:
            metrics.budget_warnings.append(warning)
    pins = (
        pin_indexes(context, entries, heat_cfg, token_budget=pin_budget) if cfg.heat else set()
    )

    if cfg.heat:
        kept, _tokens = select_keep_set(
            context,
            budget=budget,
            keep_recent_items=cfg.keep_recent,
            min_kept_items=4,
            pins=pins,
            pin_budget=pin_budget,
        )
    else:
        start, _tokens = select_keep_slice(
            context, budget=budget, keep_recent_items=cfg.keep_recent, min_kept_items=4
        )
        kept = set(range(start, len(context)))

    deduped, dedup_records = (
        dedup_repeated_reads(context, kept) if cfg.dedup else (context, [])
    )

    # 压缩前现场：目标、热目标、近 60 步结果是否被保留。
    objective_index = next(
        (
            at
            for at, entry in enumerate(context)
            if entry.type == "message" and entry.role == "user" and entry.text().strip()
        ),
        None,
    )
    last_user_index = next(
        (
            at
            for at in range(len(context) - 1, -1, -1)
            if at != objective_index
            and context[at].type == "message"
            and context[at].role == "user"
            and context[at].text().strip()
        ),
        None,
    )
    # 与插件一致：首条用户消息（目标）与最近一条用户指令是锚点，逐字保留。
    kept |= {at for at in (objective_index, last_user_index) if at is not None}
    call_at = {
        entry.call_id: at for at, entry in enumerate(context) if entry.type == "function_call"
    }
    recent_outputs = [
        at
        for at, entry in enumerate(context)
        if entry.type == "function_call_output"
        and entry.call_id in call_at
        and len(context) - call_at[entry.call_id] <= 60
    ]
    hot_index = _latest_result_index(context, hot_path) if hot_path else None

    kept_items = [deduped[index] for index in sorted(kept)]
    tokens_after = sum(estimate_item_tokens(item) for item in kept_items)

    ledger = ""
    if cfg.ledger:
        ledger = _ledger_for(context, previous_ledger)
        if ledger:
            ledger_item = Item(
                type="message",
                role="user",
                content=[
                    ContentPart(
                        type="text", text=f"<decision-ledger>\n{ledger}\n</decision-ledger>"
                    )
                ],
            )
            kept_items.insert(0, ledger_item)
            tokens_after += estimate_item_tokens(ledger_item)

    if hot_path is not None:
        metrics.hot_checks += 1
        if hot_index is not None and hot_index in kept:
            metrics.hot_kept += 1
    if objective_index is not None:
        metrics.objective_checks += 1
        if objective_index in kept:
            metrics.objective_kept += 1
    if recent_outputs:
        metrics.recent_checks += len(recent_outputs)
        metrics.recent_kept += sum(1 for at in recent_outputs if at in kept)
    metrics.pins_total += len(pins)
    metrics.dedup_total += len(dedup_records)
    metrics.compactions += 1
    metrics.kept_tokens.append(tokens_after)
    # 压后 token/target：P2 的 target 含 fixed 开销，而离线 token 只算条目，
    # 所以把模拟的 fixed 加进分子；旧比例模式的 target 本就不含 fixed，保持原口径。
    request_tokens_after = (
        tokens_after if cfg.legacy_thresholds() else tokens_after + fixed_tokens
    )
    kept_ratio = request_tokens_after / target_tokens if target_tokens > 0 else 0.0
    expected_from = (
        0 if metrics.last_material_through < 0 else metrics.last_material_through + 1
    )
    range_ok = (
        material_from_seq == expected_from
        and material_from_seq <= material_through_seq
    )
    metrics.material_range_checks += 1
    if range_ok:
        metrics.material_range_ok += 1
    metrics.last_material_through = material_through_seq
    metrics.same_turn_intervals.append(interval_rounds)
    metrics.trigger_counts[trigger_source] = (
        metrics.trigger_counts.get(trigger_source, 0) + 1
    )
    metrics.timeline.append(
        CompactionEvent(
            round=round_no,
            dropped=len(context) - len(kept_items),
            kept=len(kept_items),
            pins=len(pins),
            dedup=len(dedup_records),
            tokens_after=tokens_after,
            hot_kept=hot_index is not None and hot_index in kept,
            objective_kept=objective_index is None or objective_index in kept,
            edit_dense=edit_dense,
            generation=generation,
            interval_rounds=interval_rounds,
            trigger_tokens=trigger_tokens,
            trigger_source=trigger_source,
            calibrated_tokens=calibrated_tokens,
            target_tokens=target_tokens,
            degrade_tokens=degrade_tokens,
            fixed_tokens=fixed_tokens,
            available_tokens=available_tokens,
            pin_budget_tokens=pin_budget,
            recent_budget_tokens=budget,
            kept_ratio=round(kept_ratio, 4),
            material_from_seq=material_from_seq,
            material_through_seq=material_through_seq,
            material_range_ok=range_ok,
        )
    )

    calls: dict[str, str] = {}
    for entry in context:
        if entry.type == "function_call" and entry.call_id:
            target = tool_target(entry.name, entry.arguments)
            if target is not None:
                calls[entry.call_id] = target.path
    dropped_paths = {
        calls[entry.call_id]
        for at, entry in enumerate(context)
        if entry.type == "function_call_output" and at not in kept and entry.call_id in calls
    }
    return _CompactionOutcome(
        items=kept_items,
        ledger=ledger,
        dropped_paths=dropped_paths,
        tokens_after=tokens_after,
    )


# ---------------------------------------------------------------- 报告


def verdict(metrics: TurnMetrics) -> list[str]:
    """给出人看的结论：哪些指标越过了经验线。"""
    notes: list[str] = []
    if metrics.compactions > 8:
        notes.append(
            f"压缩 {metrics.compactions} 次（>8）：上下文装不住，优先查单轮工具结果体积"
            f"（中位 {metrics.result_chars_median} 字符）"
        )
    if metrics.hot_rate < 0.9 and metrics.hot_checks:
        notes.append(
            f"热目标存活 {metrics.hot_rate:.0%}（<90%）：正在改的原文可能被压走，"
            "考虑提高钉住预算或降低 pressure"
        )
    if metrics.edit_target_rate < 0.9 and metrics.edit_target_checks:
        notes.append(
            f"编辑时原文在上下文的只有 {metrics.edit_target_rate:.0%}"
            f"（{metrics.edit_target_kept}/{metrics.edit_target_checks}）："
            "模型只能重读或改用 apply_patch"
        )
    if metrics.objective_rate < 1.0:
        notes.append(f"用户目标在 {metrics.objective_checks - metrics.objective_kept} 次压缩后丢失")
    if metrics.recent_rate < 0.8 and metrics.recent_checks:
        notes.append(
            f"近 60 步结果存活 {metrics.recent_rate:.0%}（<80%）：模型会重新读刚看过的内容"
        )
    if metrics.first_write_round is None and metrics.compactions > 0 and metrics.rounds > 30:
        notes.append(
            f"{metrics.rounds} 轮、{metrics.compactions} 次压缩仍没有一次写操作："
            "取证实证化，优先查压缩抖动"
        )
    elif metrics.first_write_round is not None and metrics.first_write_round > 60:
        notes.append(f"首次写文件在第 {metrics.first_write_round} 轮（>60）：取证阶段偏长")
    if metrics.duplicate_rate > 0.3 and metrics.reads >= 10:
        notes.append(
            f"重复读 {metrics.duplicate_rate:.0%}（>30%）：读去重或小窗口取证没生效"
        )
    if metrics.rereads_after_compaction > 5:
        notes.append(
            f"压缩后被迫重读 {metrics.rereads_after_compaction} 次：热目标没钉住或预算太小"
        )
    if metrics.edit_failures_without_source:
        notes.append(
            f"{metrics.edit_failures_without_source} 次编辑失败发生在原文已被压走之后"
            "（应改用 apply_patch 或提高钉住预算）"
        )
    if metrics.kept_ratio_violations:
        notes.append(
            f"{metrics.kept_ratio_violations} 次压后 token/target > "
            f"{MAX_KEPT_TOKEN_RATIO:.1f}×（最大 {metrics.max_kept_ratio:.2f}×）："
            "target 没压到，或 fixed/锚点挤占了可用预算"
        )
    if metrics.material_range_checks and metrics.material_range_rate < 1.0:
        notes.append(
            f"material range 正确率 {metrics.material_range_rate:.0%}："
            "有代次从旧前缀重摘或区间为空（应只摘 prev.through 之后的增量）"
        )
    if not notes:
        notes.append("未触发经验阈值")
    return notes


def render(metrics: TurnMetrics, config: EvalConfig | None = None) -> str:
    """人读报告：关键指标 + 时间线 + 结论。"""
    cfg = config or EvalConfig()
    trigger_tokens, trigger_source, d_source = cfg.trigger()
    if cfg.legacy_thresholds():
        mode_line = (
            f"旧比例模式 · 触发 {cfg.pressure:.0%}×窗口={trigger_tokens:,}"
            f" · target {cfg.target:.0%}×窗口"
        )
    else:
        d, _ = cfg.degradation()
        target_tokens, degrade_tokens, _available, _warnings = cfg.target_tokens(
            trigger_tokens
        )
        mode_line = (
            f"D {d:,}（{d_source}）· 触发 min(D,0.75W)={trigger_tokens:,}"
            f"（{trigger_source}）· target {target_tokens:,} · degrade {degrade_tokens:,}"
            f" · fixed {cfg.fixed_tokens():,}"
        )
    hot_line = (
        f"热目标存活 {metrics.hot_kept}/{metrics.hot_checks}（{metrics.hot_rate:.0%}）"
        if metrics.hot_checks
        else "热目标存活 —（本轮没有可追踪的热目标）"
    )
    edit_line = (
        f"编辑时原文在上下文 {metrics.edit_target_kept}/{metrics.edit_target_checks}"
        f"（{metrics.edit_target_rate:.0%}）"
        if metrics.edit_target_checks
        else "编辑时原文在上下文 —（本轮没有 edit 调用）"
    )
    lines = [
        f"配置 {cfg.label()} · 窗口 {cfg.window:,} · {mode_line}"
        f" · pin {cfg.pin_ratio:.0%}"
        f" · 热度 {'开' if cfg.heat else '关'}"
        + ("" if cfg.ledger else " · 账本关"),
        "",
        f"轮数 {metrics.rounds} · 压缩 {metrics.compactions}"
        f"（每 {metrics.rounds_per_compaction:.0f} 轮一次）",
        f"首次写文件：{metrics.first_write_round if metrics.first_write_round else '从未'}"
        f" · 写操作 {metrics.writes} 次 · 编辑 {metrics.edit_calls} 次"
        f"（失败 {metrics.edit_failures}，其中原文已被压走 {metrics.edit_failures_without_source}）",
        f"读 {metrics.reads} 次 · 重复读 {metrics.duplicate_reads}"
        f"（{metrics.duplicate_rate:.0%}）· 压缩后被迫重读 {metrics.rereads_after_compaction} 次",
        f"工具结果中位 {metrics.result_chars_median} 字符 · 每次保留 ~{metrics.avg_kept_tokens:,} token",
        f"{hot_line} · 目标存活 {metrics.objective_rate:.0%}"
        f" · 近 60 步结果存活 {metrics.recent_rate:.0%}",
        edit_line,
        f"钉住合计 {metrics.pins_total} 条 · 去重 {metrics.dedup_total} 条"
        f" · record_decision {metrics.decision_calls} 次",
    ]
    if metrics.timeline:
        triggers = "、".join(
            f"{source}×{count}" for source, count in sorted(metrics.trigger_counts.items())
        )
        lines.extend(
            [
                f"material range 正确 {metrics.material_range_ok}/"
                f"{metrics.material_range_checks}（{metrics.material_range_rate:.0%}）"
                f" · 同 turn 压缩间隔 中位 {metrics.median_compaction_interval} 轮"
                f"（最短 {metrics.min_compaction_interval}）· 触发 {metrics.compactions} 次"
                f"（{triggers}）",
                f"压后 token/target 中位 {metrics.median_kept_ratio:.2f}×"
                f"（最大 {metrics.max_kept_ratio:.2f}×）"
                f" · 超 {MAX_KEPT_TOKEN_RATIO:.1f}× {metrics.kept_ratio_violations} 次",
            ]
        )
    else:
        lines.append("material range / 压缩间隔 —（本轮没有压缩）")
    facts_rate = metrics.facts_evidence_rate
    lines.append(
        "facts 证据可核对率 "
        + (f"{facts_rate:.0%}" if facts_rate is not None else "—（评估器不生成 facts，保持 n/a）")
    )
    if metrics.budget_warnings:
        lines.append("预算告警：" + "；".join(metrics.budget_warnings))
    if metrics.timeline:
        lines.extend(["", "压缩时间线："])
        for event in metrics.timeline:
            flags = []
            if event.edit_dense:
                flags.append("编辑密集")
            if not event.hot_kept:
                flags.append("热目标丢失")
            if not event.objective_kept:
                flags.append("目标丢失")
            suffix = f" · {'/'.join(flags)}" if flags else ""
            lines.append(
                f"  #{event.round:>3} 轮 [G{event.generation} +{event.interval_rounds}]"
                f"  丢 {event.dropped:>3} 条 · 留 {event.kept:>3} 条"
                f" · 钉 {event.pins:>2} · 去重 {event.dedup:>2}"
                f" · {event.tokens_after:,} token"
                f" / target {event.target_tokens:,}（{event.kept_ratio:.2f}×）{suffix}"
            )
    lines.extend(["", "结论："])
    lines.extend(f"- {note}" for note in verdict(metrics))
    return "\n".join(lines)


def render_compare(rows: list[tuple[EvalConfig, TurnMetrics]]) -> str:
    """多配置对照表：同一份语料、不同策略并排看。"""
    header = (
        f"{'配置':<14}{'压缩':>4}{'每N轮':>7}{'首写':>6}{'热存活':>7}"
        f"{'编辑原文':>8}{'目标':>6}{'近60步':>7}{'重复读':>7}{'重读':>6}{'保留token':>9}"
        f"{'压后/目标':>10}{'range':>7}"
    )
    lines = [header, "-" * len(header)]
    for config, metrics in rows:
        first_write = metrics.first_write_round if metrics.first_write_round else "—"
        ratio = f"{metrics.max_kept_ratio:.2f}" if metrics.kept_ratios else "—"
        range_text = f"{metrics.material_range_rate:.0%}" if metrics.material_range_checks else "—"
        lines.append(
            f"{config.label():<14}{metrics.compactions:>4}"
            f"{metrics.rounds_per_compaction:>7.0f}{str(first_write):>6}"
            f"{metrics.hot_rate:>7.0%}{metrics.edit_target_rate:>8.0%}{metrics.objective_rate:>6.0%}"
            f"{metrics.recent_rate:>7.0%}{metrics.duplicate_rate:>7.0%}"
            f"{metrics.rereads_after_compaction:>6}{metrics.avg_kept_tokens:>9,}"
            f"{ratio:>10}{range_text:>7}"
        )
    return "\n".join(lines)


def variants() -> dict[str, EvalConfig]:
    """常用对照组：用来回答「哪个旋钮真的有用」。"""
    return {
        # 默认组 = P2 的 D 归一（T1/T2 + D 归一 target）。
        "heat": EvalConfig(name="heat"),
        # 旧 0.6/0.85 比例公式，用于 A/B 与回滚验证。
        "legacy": EvalConfig(name="legacy", legacy_ratio_mode=True),
        "heat-pin40": EvalConfig(
            name="heat-pin40",
            pin_ratio=0.40,
            edit_dense_pin_ratio=0.40,
            edit_dense_min_edits=1,
        ),
        "no-prune": EvalConfig(name="no-prune", prune_threshold_chars=None),
        "no-dedup": EvalConfig(name="no-dedup", dedup=False),
        "no-ledger": EvalConfig(name="no-ledger", ledger=False),
        "tail": EvalConfig(name="tail", heat=False, legacy_ratio_mode=True),
    }


@dataclass(frozen=True)
class EvalGate:
    """方案 §9.2 的离线门禁默认值；可按语料覆盖。

    `min_rounds_per_compaction` 以 p50 2,500 token/轮为基准；语料实测 p50
    更低时按 `22×2500/p50` 收紧（触发线固定，轮均更小就该间隔更多轮）。
    """

    min_rounds_per_compaction: float = 22.0
    reference_round_tokens: int = 2_500
    max_kept_token_ratio: float = MAX_KEPT_TOKEN_RATIO
    #: 旧「≤8 次/长 turn」保留为诊断线，不再是主门禁。
    max_compactions: int = 8
    min_hot_rate: float = 0.9
    min_edit_target_rate: float = 0.9
    min_recent_rate: float = 0.8
    min_objective_rate: float = 1.0
    max_rereads: int = 5
    max_edit_failures_without_source: int = 0
    min_material_range_rate: float = 1.0
    min_facts_evidence_rate: float = 1.0


def gate_failures(
    metrics: TurnMetrics,
    config: EvalConfig | None = None,
    gate: EvalGate | None = None,
) -> list[str]:
    """按方案 §9.2 给出门禁失败项；只收客观越线，不掺建议。"""
    limits = gate or EvalGate()
    failures: list[str] = []

    if metrics.compactions:
        required = limits.min_rounds_per_compaction
        p50 = metrics.p50_round_tokens
        if p50 > 0:
            required = required * limits.reference_round_tokens / p50
        if metrics.rounds_per_compaction < required:
            failures.append(
                f"压缩间隔 {metrics.rounds_per_compaction:.1f} 轮 < "
                f"{required:.1f} 轮（p50 {p50} token/轮）：压后 target 太高或触发太晚/太早"
            )
    if metrics.compactions > limits.max_compactions:
        failures.append(f"压缩 {metrics.compactions} 次 > {limits.max_compactions}（诊断线）")

    if metrics.kept_ratios and metrics.max_kept_ratio > limits.max_kept_token_ratio:
        failures.append(
            f"压后 token/target 最大 {metrics.max_kept_ratio:.2f}× > "
            f"{limits.max_kept_token_ratio:.1f}×"
        )
    if metrics.material_range_checks and (
        metrics.material_range_rate < limits.min_material_range_rate
    ):
        failures.append(
            f"material range 正确率 {metrics.material_range_rate:.0%} < "
            f"{limits.min_material_range_rate:.0%}"
        )
    facts_rate = metrics.facts_evidence_rate
    if facts_rate is not None and facts_rate < limits.min_facts_evidence_rate:
        failures.append(
            f"facts 证据可核对率 {facts_rate:.0%} < "
            f"{limits.min_facts_evidence_rate:.0%}"
        )

    if metrics.hot_checks and metrics.hot_rate < limits.min_hot_rate:
        failures.append(
            f"热目标存活 {metrics.hot_rate:.0%} < {limits.min_hot_rate:.0%}"
        )
    if metrics.edit_target_checks and (
        metrics.edit_target_rate < limits.min_edit_target_rate
    ):
        failures.append(
            f"编辑时原文在上下文 {metrics.edit_target_rate:.0%} < "
            f"{limits.min_edit_target_rate:.0%}"
        )
    if metrics.objective_checks and (
        metrics.objective_rate < limits.min_objective_rate
    ):
        failures.append("用户目标在压缩后丢失")
    if metrics.recent_checks and metrics.recent_rate < limits.min_recent_rate:
        failures.append(
            f"近 60 步结果存活 {metrics.recent_rate:.0%} < "
            f"{limits.min_recent_rate:.0%}"
        )
    if metrics.rereads_after_compaction > limits.max_rereads:
        failures.append(
            f"压缩后被迫重读 {metrics.rereads_after_compaction} 次 > "
            f"{limits.max_rereads}"
        )
    if (
        metrics.edit_failures_without_source
        > limits.max_edit_failures_without_source
    ):
        failures.append(
            f"{metrics.edit_failures_without_source} 次编辑失败源于原文被压走"
        )
    return failures


def ab_configs(base: EvalConfig | None = None) -> dict[str, EvalConfig]:
    """同一组参数下的旧比例 / D 归一两个配置，用于 A/B。

    注意：窗口 <64K 时两边都会自动走旧比例（fixed 与窗口同量级），A/B 要在
    ≥64K 的窗口上做才有意义。
    """
    base = base or EvalConfig()
    return {
        "legacy": replace(base, name="legacy", legacy_ratio_mode=True),
        "d-norm": replace(base, name="d-norm", legacy_ratio_mode=False),
    }


def _first_compaction_round(metrics: TurnMetrics) -> int | None:
    return metrics.timeline[0].round if metrics.timeline else None


def ab_compare(items: list[Item], base: EvalConfig | None = None) -> dict[str, Any]:
    """跑旧 0.6/0.85 与 D 归一两条曲线，返回并排指标与差值。"""
    configs = ab_configs(base)
    legacy = evaluate(items, configs["legacy"])
    d_norm = evaluate(items, configs["d-norm"])
    legacy_first = _first_compaction_round(legacy)
    d_first = _first_compaction_round(d_norm)
    return {
        "window": configs["d-norm"].window,
        "degradation_token": configs["d-norm"].degradation()[0],
        "legacy": {
            "trigger_tokens": configs["legacy"].trigger()[0],
            "metrics": legacy.to_dict(),
            "gate_failures": gate_failures(legacy, configs["legacy"]),
        },
        "d_norm": {
            "trigger_tokens": configs["d-norm"].trigger()[0],
            "metrics": d_norm.to_dict(),
            "gate_failures": gate_failures(d_norm, configs["d-norm"]),
        },
        "delta": {
            "compactions": d_norm.compactions - legacy.compactions,
            "rounds_per_compaction": round(
                d_norm.rounds_per_compaction - legacy.rounds_per_compaction, 2
            ),
            "first_compaction_round": (
                d_first - legacy_first
                if d_first is not None and legacy_first is not None
                else None
            ),
            "avg_kept_tokens": d_norm.avg_kept_tokens - legacy.avg_kept_tokens,
            "max_kept_ratio": round(
                d_norm.max_kept_ratio - legacy.max_kept_ratio, 3
            ),
        },
    }


def render_ab(items: list[Item], base: EvalConfig | None = None) -> str:
    """旧比例 vs D 归一的并排报告（人读版）。"""
    configs = ab_configs(base)
    legacy = evaluate(items, configs["legacy"])
    d_norm = evaluate(items, configs["d-norm"])
    d, d_source = configs["d-norm"].degradation()

    def first(metrics: TurnMetrics) -> str:
        value = _first_compaction_round(metrics)
        return str(value) if value is not None else "—"

    def ratio(metrics: TurnMetrics) -> str:
        return f"{metrics.max_kept_ratio:.2f}" if metrics.kept_ratios else "—"

    def range_rate(metrics: TurnMetrics) -> str:
        return f"{metrics.material_range_rate:.0%}" if metrics.material_range_checks else "—"

    rows = [
        ("触发线", f"{configs['legacy'].trigger()[0]:,}", f"{configs['d-norm'].trigger()[0]:,}"),
        ("压缩次数", str(legacy.compactions), str(d_norm.compactions)),
        ("每N轮", f"{legacy.rounds_per_compaction:.1f}", f"{d_norm.rounds_per_compaction:.1f}"),
        ("首压轮", first(legacy), first(d_norm)),
        ("压后/target", ratio(legacy), ratio(d_norm)),
        ("material range", range_rate(legacy), range_rate(d_norm)),
        ("热存活", f"{legacy.hot_rate:.0%}", f"{d_norm.hot_rate:.0%}"),
        ("编辑原文", f"{legacy.edit_target_rate:.0%}", f"{d_norm.edit_target_rate:.0%}"),
        ("门禁失败", str(len(gate_failures(legacy, configs["legacy"]))),
         str(len(gate_failures(d_norm, configs["d-norm"])))),
    ]
    header = f"{'指标':<14}{'legacy':>12}{'d-norm':>12}{'差':>10}"
    lines = [
        f"legacy vs D 归一 A/B（窗口 {configs['d-norm'].window:,} · "
        f"D {d:,}（{d_source}））",
        header,
        "-" * len(header),
    ]
    for name, legacy_value, d_value in rows:
        try:
            legacy_number = float(legacy_value.replace(",", "").rstrip("%"))
            d_number = float(d_value.replace(",", "").rstrip("%"))
            delta = f"{d_number - legacy_number:+.2f}"
        except (AttributeError, ValueError):
            delta = "—"
        lines.append(f"{name:<14}{legacy_value:>12}{d_value:>12}{delta:>10}")
    return "\n".join(lines)


def aggregate(results: Iterable[TurnMetrics]) -> dict[str, Any]:
    """多轮汇总：给批量评估用（取中位数，避免被极端轮次拉偏）。"""
    rows = list(results)
    if not rows:
        return {"turns": 0}

    def median(values: list[float]) -> float:
        return round(statistics.median(values), 2) if values else 0.0

    return {
        "turns": len(rows),
        "rounds_total": sum(row.rounds for row in rows),
        "compactions_total": sum(row.compactions for row in rows),
        "rounds_per_compaction": median(
            [row.rounds_per_compaction for row in rows if row.compactions]
        ),
        "hot_rate": median([row.hot_rate for row in rows if row.hot_checks]),
        "edit_target_rate": median(
            [row.edit_target_rate for row in rows if row.edit_target_checks]
        ),
        "recent_rate": median([row.recent_rate for row in rows if row.recent_checks]),
        "objective_rate": median([row.objective_rate for row in rows if row.objective_checks]),
        "duplicate_rate": median([row.duplicate_rate for row in rows if row.reads]),
        "first_write_round": median(
            [row.first_write_round for row in rows if row.first_write_round]
        ),
        "rereads_after_compaction": sum(row.rereads_after_compaction for row in rows),
        "edit_failures": sum(row.edit_failures for row in rows),
        "edit_failures_without_source": sum(
            row.edit_failures_without_source for row in rows
        ),
        "material_range_rate": (
            median([row.material_range_rate for row in rows if row.material_range_checks])
            if any(row.material_range_checks for row in rows)
            else 1.0
        ),
        "max_kept_ratio": median([row.max_kept_ratio for row in rows if row.kept_ratios]),
        "min_compaction_interval": median(
            [
                row.min_compaction_interval
                for row in rows
                if row.same_turn_intervals
            ]
        ),
        "trigger_counts": {
            source: sum(row.trigger_counts.get(source, 0) for row in rows)
            for source in sorted({key for row in rows for key in row.trigger_counts})
        },
        "facts_evidence_rate": (
            median(
                [
                    row.facts_evidence_rate
                    for row in rows
                    if row.facts_evidence_rate is not None
                ]
            )
            if any(row.facts_evidence_rate is not None for row in rows)
            else None
        ),
    }

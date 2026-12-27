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
from dataclasses import dataclass, field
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


@dataclass
class EvalConfig:
    """一份待评估的压缩策略参数（对齐 context.compaction 的配置）。"""

    name: str = "heat"
    window: int = DEFAULT_WINDOW
    pressure: float = 0.75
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

    def label(self) -> str:
        return self.name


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


# ---------------------------------------------------------------- 回放


def evaluate(items: list[Item], config: EvalConfig | None = None) -> TurnMetrics:
    """按配置重放一轮请求，返回指标。"""
    cfg = config or EvalConfig()
    metrics = TurnMetrics()
    if not items:
        return metrics

    hot_path = _hot_path(items)
    seen_reads: dict[tuple[str, int, int], int] = {}
    dropped_paths: set[str] = set()
    pending_edits: dict[str, str] = {}
    context: list[Item] = []
    ledger = ""
    round_no = 0

    for index, item in enumerate(items):
        if _is_round_start(items, index):
            round_no += 1
            metrics.rounds += 1
            tokens = sum(estimate_item_tokens(entry) for entry in context)
            if tokens >= cfg.pressure * cfg.window:
                outcome = _compact(context, cfg, metrics, round_no, hot_path, ledger)
                context, ledger = outcome.items, outcome.ledger
                dropped_paths |= outcome.dropped_paths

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

    return metrics


def _compact(
    context: list[Item],
    cfg: EvalConfig,
    metrics: TurnMetrics,
    round_no: int,
    hot_path: str | None,
    previous_ledger: str,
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
    budget_ratio = max(0.30, 0.85 - pin_ratio) if edit_dense else cfg.target
    budget = max(1, int(cfg.window * budget_ratio))
    pin_budget = max(1, int(cfg.window * pin_ratio)) if cfg.heat else 0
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
    return _CompactionOutcome(items=kept_items, ledger=ledger, dropped_paths=dropped_paths)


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
    if not notes:
        notes.append("未触发经验阈值")
    return notes


def render(metrics: TurnMetrics, config: EvalConfig | None = None) -> str:
    """人读报告：关键指标 + 时间线 + 结论。"""
    cfg = config or EvalConfig()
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
        f"配置 {cfg.label()} · 窗口 {cfg.window:,} · pressure {cfg.pressure:.0%}"
        f" · target {cfg.target:.0%} · pin {cfg.pin_ratio:.0%}"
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
                f"  #{event.round:>3} 轮  丢 {event.dropped:>3} 条 · 留 {event.kept:>3} 条"
                f" · 钉 {event.pins:>2} · 去重 {event.dedup:>2}"
                f" · {event.tokens_after:,} token{suffix}"
            )
    lines.extend(["", "结论："])
    lines.extend(f"- {note}" for note in verdict(metrics))
    return "\n".join(lines)


def render_compare(rows: list[tuple[EvalConfig, TurnMetrics]]) -> str:
    """多配置对照表：同一份语料、不同策略并排看。"""
    header = (
        f"{'配置':<14}{'压缩':>4}{'每N轮':>7}{'首写':>6}{'热存活':>7}"
        f"{'编辑原文':>8}{'目标':>6}{'近60步':>7}{'重复读':>7}{'重读':>6}{'保留token':>9}"
    )
    lines = [header, "-" * len(header)]
    for config, metrics in rows:
        first_write = metrics.first_write_round if metrics.first_write_round else "—"
        lines.append(
            f"{config.label():<14}{metrics.compactions:>4}"
            f"{metrics.rounds_per_compaction:>7.0f}{str(first_write):>6}"
            f"{metrics.hot_rate:>7.0%}{metrics.edit_target_rate:>8.0%}{metrics.objective_rate:>6.0%}"
            f"{metrics.recent_rate:>7.0%}{metrics.duplicate_rate:>7.0%}"
            f"{metrics.rereads_after_compaction:>6}{metrics.avg_kept_tokens:>9,}"
        )
    return "\n".join(lines)


def variants() -> dict[str, EvalConfig]:
    """常用对照组：用来回答「哪个旋钮真的有用」。"""
    return {
        "heat": EvalConfig(name="heat"),
        "heat-pin40": EvalConfig(
            name="heat-pin40",
            pin_ratio=0.40,
            edit_dense_pin_ratio=0.40,
            edit_dense_min_edits=1,
        ),
        "no-prune": EvalConfig(name="no-prune", prune_threshold_chars=None),
        "no-dedup": EvalConfig(name="no-dedup", dedup=False),
        "no-ledger": EvalConfig(name="no-ledger", ledger=False),
        "tail": EvalConfig(name="tail", heat=False),
    }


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
    }

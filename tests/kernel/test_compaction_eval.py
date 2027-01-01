"""压缩评估器：用合成语料验证指标口径（热存活 / 被迫重读 / 编辑失败归因）。"""

from __future__ import annotations

import json
from dataclasses import replace

from portico.kernel.compaction_eval import (
    CompactionEvent,
    EvalConfig,
    EvalGate,
    TurnMetrics,
    ab_compare,
    aggregate,
    evaluate,
    gate_failures,
    render,
    render_ab,
    render_compare,
    variants,
    verdict,
)
from portico.kernel.types import ContentPart, Item


def _msg(role: str, text: str) -> Item:
    return Item(type="message", role=role, content=[ContentPart(type="text", text=text)])


def _call(call_id: str, name: str, **arguments) -> Item:
    return Item(type="function_call", call_id=call_id, name=name, arguments=arguments)


def _out(call_id: str, text: str) -> Item:
    return Item(
        type="function_call_output", call_id=call_id, content=[ContentPart(type="text", text=text)]
    )


def _read(call_id: str, path: str, text: str) -> list[Item]:
    return [_call(call_id, "read", path=path, offset=0, limit=50), _out(call_id, text)]


def _history(rounds: int, *, size: int = 400) -> list[Item]:
    items = [_msg("user", "把 P2 的价目表分档做完")]
    for index in range(rounds):
        items += _read(f"r{index}", f"src/f{index % 3}.py", f"第 {index} 段" * size)
    return items


def _fat_history(rounds: int, *, chars: int = 10_000) -> list[Item]:
    """每轮约 2.5k token 的长会话：用于 D 归一的触发/间隔/预算断言。"""
    items = [_msg("user", "把 P2 的价目表分档做完")]
    for index in range(rounds):
        items += _read(f"r{index}", f"src/f{index % 3}.py", "a" * chars)
    return items


def _d_config(**overrides) -> EvalConfig:
    return EvalConfig(prune_threshold_chars=None, **overrides)


def test_compaction_happens_and_hot_target_survives():
    items = _history(24)
    items += [
        _call("e1", "edit", path="src/f0.py", old_string="x", new_string="y"),
        _out("e1", "编辑 src/f0.py：替换 1 处（+1 −1）"),
    ]
    metrics = evaluate(items, EvalConfig(window=2000, pressure=0.75))
    assert metrics.compactions > 0
    assert metrics.hot_checks == metrics.compactions
    assert metrics.hot_rate >= 0.5, "热目标至少要被保住在半数以上的压缩里"
    assert metrics.first_write_round is not None
    assert metrics.avg_kept_tokens > 0


def test_tail_mode_loses_hot_target_more_than_heat():
    items = _history(24)
    items += [
        _call("e1", "edit", path="src/f0.py", old_string="x", new_string="y"),
        _out("e1", "编辑 src/f0.py：替换 1 处（+1 −1）"),
    ]
    heat = evaluate(items, EvalConfig(window=2000))
    tail = evaluate(items, EvalConfig(window=2000, heat=False))
    assert heat.hot_rate >= tail.hot_rate


def test_forced_reread_after_compaction_is_counted():
    items = [_msg("user", "先看看实现")]
    items += _read("r0", "src/a.py", "a 的实现" * 400)
    for index in range(1, 26):
        items += _read(f"r{index}", f"src/other{index}.py", f"其它{index}" * 400)
    items += _read("again", "src/a.py", "a 的实现" * 400)
    metrics = evaluate(items, EvalConfig(window=2000, pressure=0.75))
    assert metrics.compactions > 0
    assert metrics.rereads_after_compaction >= 1, "压缩后重读同一路径要被记一笔"


def test_edit_failure_without_source_is_attributed():
    items = [_msg("user", "改 a.py")]
    items += _read("r0", "src/a.py", "a 的实现" * 400)
    for index in range(1, 26):
        items += _read(f"r{index}", f"src/other{index}.py", f"其它{index}" * 400)
    items += [
        _call("e1", "edit", path="src/a.py", old_string="原文", new_string="新文"),
        _out("e1", "old_string 在 src/a.py 里没有匹配（0 处）。请先 read 确认内容，再逐字复制。"),
    ]
    metrics = evaluate(items, EvalConfig(window=2000, pressure=0.75))
    assert metrics.edit_failures == 1
    assert metrics.edit_failures_without_source == 1


def test_duplicate_reads_and_decisions_are_counted():
    items = [_msg("user", "x")]
    items += _read("r0", "src/a.py", "内容")
    items += _read("r1", "src/a.py", "内容")
    items += [_call("d1", "record_decision", content="用 Decimal")]
    metrics = evaluate(items, EvalConfig(window=100_000))
    assert metrics.duplicate_reads == 1
    assert metrics.decision_calls == 1


def test_report_and_json_are_stable():
    items = _history(12)
    metrics = evaluate(items, EvalConfig(window=2000))
    text = render(metrics, EvalConfig(window=2000))
    assert "热目标存活" in text and "结论" in text
    payload = metrics.to_dict()
    json.dumps(payload)  # 必须可序列化
    assert payload["compactions"] == metrics.compactions
    assert payload["material_range_rate"] == 1.0
    assert payload["facts_evidence_rate"] is None
    assert "n/a" in payload["facts_evidence_note"]
    assert aggregate([metrics])["turns"] == 1
    assert "tail" in variants()
    assert "legacy" in variants()


def test_compare_table_renders_all_variants():
    items = _history(12)
    rows = [(config, evaluate(items, config)) for config in variants().values()]
    table = render_compare(rows)
    assert "heat" in table and "tail" in table
    assert "压后/目标" in table
    assert verdict(evaluate(items, EvalConfig(window=2000)))


# ---------------------------------------------------------------- P2：D 归一


def test_d_norm_trigger_and_target_follow_p2():
    """T1/T2、target/degrade、fixed 与 0.5D 上限都按方案 §6.1。"""
    cfg = EvalConfig()
    assert cfg.degradation() == (85_000, "config")
    assert cfg.trigger() == (85_000, "T1", "config")
    assert cfg.fixed_tokens() == 4_000
    target, degrade, available, warnings = cfg.target_tokens()
    assert (target, degrade, available) == (25_500, 17_000, 21_500)
    assert target < cfg.trigger()[0] and target <= int(85_000 * 0.5)
    assert warnings == []

    # fixed 22k（system+tools 18k + checkpoint 4k）时 target≈30k、degrade≈26k。
    heavy = EvalConfig(fixed_system_tokens=18_000)
    assert heavy.fixed_tokens() == 22_000
    assert heavy.target_tokens()[:3] == (30_000, 26_000, 8_000)

    # T2：0.75×W < D 时窗口兜底先触发。
    assert EvalConfig(window=100_000).trigger() == (75_000, "T2", "config")
    # 未标定 D 回退 min(0.6W, 120k)。
    assert EvalConfig(degradation_token=None).degradation() == (78_643, "fallback")
    # 窗口 <64K 自动退回旧比例公式。
    small = EvalConfig(window=2_000)
    assert small.trigger() == (1_500, "legacy", "legacy")
    assert small.target_tokens()[0] == 1_200


def test_target_warns_when_fixed_eats_available():
    """fixed+8k ≥ 0.5D 时 target 被 0.5D 夹住并告警，degrade 没有下调空间。"""
    tight = EvalConfig(fixed_system_tokens=96_000)  # fixed = 100k
    target, degrade, available, warnings = tight.target_tokens()
    assert target == 42_500 and target <= int(85_000 * 0.5)
    assert degrade == target
    assert available == 1
    assert any("T4 没有下调空间" in warning for warning in warnings)


def test_legacy_ratio_mode_reproduces_old_060_085():
    """legacy_ratio_mode=True 逐字复现旧的 0.6/0.85 预算。"""
    cfg = EvalConfig(legacy_ratio_mode=True)
    assert cfg.trigger() == (98_304, "legacy", "legacy")
    assert cfg.target_tokens()[0] == 78_643
    assert cfg.legacy_budget(False, 0.25) == (78_643, 32_768, 78_643)
    # 编辑密集：近端 0.45W + 钉住 0.40W = 0.85W（旧 D2 的隐性水位）。
    recent, pin, target = cfg.legacy_budget(True, 0.40)
    assert (recent, pin, target) == (58_982, 52_428, 58_982)
    assert abs(recent + pin - cfg.window * 0.85) <= 2, "旧编辑密集分支实际到 0.85W"

    metrics = evaluate(_fat_history(60), cfg)
    assert metrics.timeline and metrics.timeline[0].trigger_source == "legacy"
    assert metrics.timeline[0].target_tokens == 78_643


def test_same_turn_recompact_uses_trigger_not_085():
    """压后再次到 trigger 就重压，不再等 0.85×W（否则第二次会晚约 10 轮）。"""
    metrics = evaluate(_fat_history(75), _d_config())
    assert metrics.compactions == 2
    first, second = metrics.timeline
    assert first.round < second.round
    assert all(event.trigger_tokens == 85_000 for event in metrics.timeline)
    assert all(event.trigger_source == "T1" for event in metrics.timeline)
    # 0.85×W=111,411 的旧线下，第二次要到 ~74 轮之后才触发。
    assert second.round < 70
    assert metrics.same_turn_intervals == [first.round, second.round - first.round]
    assert metrics.same_turn_recompactions == 1
    assert metrics.trigger_counts == {"T1": 2}


def test_material_range_is_contiguous_and_reported():
    metrics = evaluate(_fat_history(75), _d_config())
    assert metrics.material_range_checks == metrics.compactions
    assert metrics.material_range_rate == 1.0
    for previous, event in zip(metrics.timeline, metrics.timeline[1:], strict=False):
        assert event.material_from_seq == previous.material_through_seq + 1
        assert event.material_range_ok
    assert metrics.max_kept_ratio <= 1.1
    text = render(metrics, _d_config())
    assert "material range" in text and "压后 token/target" in text
    assert "facts 证据可核对率 —" in text


def test_edit_dense_pins_are_cut_from_available():
    """P2：pin 与近端窗口都由 target 的 available 切分，不再额外加总。"""
    items = _fat_history(75)
    extra: list[Item] = []
    for index in range(3):
        extra += [
            _call(f"e{index}", "edit", path="src/f0.py", old_string="a", new_string="b"),
            _out(f"e{index}", "编辑 src/f0.py：替换 1 处（+1 −1）"),
        ]
    items = items[:61] + extra + items[61:]

    metrics = evaluate(items, _d_config())
    event = metrics.timeline[0]
    assert event.edit_dense
    assert event.available_tokens == event.target_tokens - event.fixed_tokens
    assert event.pin_budget_tokens + event.recent_budget_tokens == event.available_tokens
    assert event.pin_budget_tokens == int(event.available_tokens * 0.40)

    # 旧模式仍是「0.85W 总量」的老切分：近端 0.45W、钉住 0.40W。
    legacy = evaluate(items, EvalConfig(prune_threshold_chars=None, legacy_ratio_mode=True))
    legacy_event = legacy.timeline[0]
    assert legacy_event.edit_dense
    assert legacy_event.target_tokens == 58_982
    assert abs(
        legacy_event.recent_budget_tokens
        + legacy_event.pin_budget_tokens
        - 131_072 * 0.85
    ) <= 2


def test_gate_defaults_follow_section_9_2():
    """§9.2 默认门禁：间隔 ≥22 轮（p50 2.5k）、压后/target ≤1.1、range 100%。"""
    event = CompactionEvent(
        round=22,
        dropped=10,
        kept=8,
        pins=1,
        dedup=0,
        tokens_after=30_000,
        hot_kept=True,
        objective_kept=True,
        edit_dense=False,
        target_tokens=30_000,
        kept_ratio=1.0,
        trigger_tokens=85_000,
        trigger_source="T1",
    )
    healthy = TurnMetrics(
        rounds=44,
        compactions=2,
        round_tokens=[2_500] * 44,
        hot_checks=2,
        hot_kept=2,
        objective_checks=2,
        objective_kept=2,
        edit_target_checks=2,
        edit_target_kept=2,
        recent_checks=10,
        recent_kept=9,
        same_turn_intervals=[22, 22],
        material_range_checks=2,
        material_range_ok=2,
        timeline=[event, replace(event, round=44)],
    )
    assert gate_failures(healthy) == []

    broken = replace(
        healthy,
        rounds=16,
        round_tokens=[2_500] * 16,
        same_turn_intervals=[8, 8],
        material_range_ok=1,
        timeline=[
            replace(event, kept_ratio=1.2),
            replace(event, round=16, kept_ratio=1.2),
        ],
    )
    failures = gate_failures(broken)
    assert any("压缩间隔" in failure for failure in failures)
    assert any("压后 token/target" in failure for failure in failures)
    assert any("material range" in failure for failure in failures)

    # 阈值可覆盖：放宽后同样的指标不再越线。
    relaxed = EvalGate(
        min_rounds_per_compaction=1.0,
        max_kept_token_ratio=2.0,
        min_material_range_rate=0.0,
    )
    assert gate_failures(broken, gate=relaxed) == []


def test_ab_compare_legacy_vs_d_norm():
    items = _fat_history(60)
    payload = ab_compare(items)
    assert payload["d_norm"]["trigger_tokens"] == 85_000
    assert payload["legacy"]["trigger_tokens"] == 98_304
    assert payload["d_norm"]["metrics"]["compactions"] <= payload["legacy"]["metrics"][
        "compactions"
    ]
    assert payload["delta"]["first_compaction_round"] < 0, "D 归一应比旧 0.75W 更早触发"
    assert payload["d_norm"]["metrics"]["material_range_rate"] == 1.0
    text = render_ab(items)
    assert "legacy" in text and "d-norm" in text and "85,000" in text


def test_anchored_calibration_simulates_observed_delta():
    base = evaluate(_fat_history(45), _d_config())
    anchored = evaluate(
        _fat_history(45),
        _d_config(anchored_calibration=True, observed_estimate_ratio=1.2),
    )
    assert anchored.calibrated_checks == anchored.rounds
    assert anchored.anchored_checks > 0
    assert anchored.timeline and base.timeline
    assert anchored.timeline[0].round <= base.timeline[0].round


def _row(seq: int, item: Item) -> dict:
    import json as _json

    if item.type == "function_call":
        content: list = []
        meta = {"call_id": item.call_id, "name": item.name, "arguments": item.arguments}
        kind = "function_call"
    elif item.type == "function_call_output":
        content = [part.model_dump(exclude_none=True) for part in item.content]
        meta = {"call_id": item.call_id}
        kind = "function_call_output"
    else:
        content = [part.model_dump(exclude_none=True) for part in item.content]
        meta = {}
        kind = "message"
    return {
        "seq": seq,
        "turn_id": "t1",
        "item_type": kind,
        "role": item.role if kind == "message" else "tool",
        "status": "completed",
        "content_json": _json.dumps(content, ensure_ascii=False),
        "meta_json": _json.dumps(meta, ensure_ascii=False),
    }


def test_cli_runs_and_gates(tmp_path):
    """CLI 能读 JSONL、输出 JSON、--strict 越线时退出 1。"""
    import importlib.util
    import sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "compaction-eval.py"
    spec = importlib.util.spec_from_file_location("compaction_eval_cli", script)
    cli = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["compaction_eval_cli"] = cli
    spec.loader.exec_module(cli)

    items = _history(24)  # 小窗口下会反复压缩，触发门禁
    rows = [_row(index, item) for index, item in enumerate(items)]
    path = tmp_path / "msgs.jsonl"
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")

    code = cli.main(["--jsonl", str(path), "--turn", "t1", "--window", "2000", "--json"])
    assert code == 0
    code = cli.main(
        ["--jsonl", str(path), "--turn", "t1", "--window", "2000", "--variant", "heat", "--strict"]
    )
    assert code == 1, "压缩次数 >8 时 --strict 应当失败"

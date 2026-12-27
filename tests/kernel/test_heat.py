"""内核测试：热度（HLCC）的纯函数。

不启插件、不调模型：只验证「哪些内容算热、钉住集怎么选、重复读怎么折、
句柄与账本长什么样」。插件层的接线在
`tests/plugins/context_compaction/test_context_compaction.py` 里测。
"""

from __future__ import annotations

from portico.kernel.compaction import dropped_records_for, estimate_item_tokens, select_keep_set
from portico.kernel.heat import (
    HeatConfig,
    build_handles,
    build_ledger,
    compute_heat,
    dedup_repeated_reads,
    extract_ledger,
    heat_by_path,
    paths_in_text,
    pin_indexes,
    render_handles,
    result_targets,
    tool_target,
)
from portico.kernel.types import ContentPart, Item


def _msg(role: str, text: str) -> Item:
    return Item(type="message", role=role, content=[ContentPart(type="text", text=text)])


def _call(call_id: str, name: str, **arguments) -> Item:
    return Item(type="function_call", call_id=call_id, name=name, arguments=arguments)


def _out(call_id: str, text: str) -> Item:
    return Item(
        type="function_call_output",
        call_id=call_id,
        content=[ContentPart(type="text", text=text)],
    )


def _todo(*, in_progress: str = "", pending: str = "") -> Item:
    todos = []
    if in_progress:
        todos.append({"id": "t1", "content": in_progress, "status": "in_progress"})
    if pending:
        todos.append({"id": "t2", "content": pending, "status": "pending"})
    return _call("todo1", "todo_write", todos=todos)


# ---------- 路径解析 ----------


def test_paths_in_text_ignores_numbers_and_flags():
    text = "cd /w && sed -n 1,95p docs/plan.md; grep -n schema src/portico/kernel/heat.py"
    assert paths_in_text(text) == ["docs/plan.md", "src/portico/kernel/heat.py"]


def test_tool_target_read_keeps_line_range():
    target = tool_target("read", {"path": "./src/a.py", "offset": 100, "limit": 20})
    assert target is not None
    assert target.path == "src/a.py"
    assert (target.start, target.end) == (100, 119)
    assert target.label() == "src/a.py L100-119"


def test_tool_target_write_covers_whole_file():
    target = tool_target("write", {"path": "docs/x.md"})
    assert target is not None and target.path == "docs/x.md" and target.start is None


def test_tool_target_parses_bash_sed_range():
    target = tool_target(
        "bash", {"command": "cd /w && sed -n 224,285p src/portico/kernel/pricing_book.yaml"}
    )
    assert target is not None
    assert target.path == "src/portico/kernel/pricing_book.yaml"
    assert (target.start, target.end) == (224, 285)


def test_tool_target_unknown_tool_is_none():
    assert tool_target("glob", {"pattern": "**/*.py"}) is None


# ---------- 热度 ----------


def _hot_history() -> list[Item]:
    """一条最小可用的历史：读热文件 → 一堆噪音 → 改热文件的计划。"""
    items: list[Item] = [_msg("user", "继续实现 src/portico/kernel/pricing.py")]
    items += [_call("c0", "read", path="src/portico/kernel/pricing.py", offset=1, limit=60)]
    items += [_out("c0", "pricing 的实现" * 40)]
    for index in range(12):
        items.append(_msg("assistant", f"噪音 {index}"))
    items.append(_todo(in_progress="P1-1 分档价 src/portico/kernel/pricing.py", pending="测试"))
    return items


def test_todo_path_is_hot_even_after_many_steps():
    items = _hot_history()
    entries = compute_heat(items, HeatConfig())
    assert 2 in entries
    entry = entries[2]
    assert entry.target is not None and entry.target.path == "src/portico/kernel/pricing.py"
    assert "todo" in entry.signals
    assert entry.heat >= HeatConfig().pin_threshold


def test_noise_has_no_heat():
    items = _hot_history()
    entries = compute_heat(items, HeatConfig())
    # 只有那条 read 结果有目标，噪音是 message，不会进热度表。
    assert set(entries) == {2}


def test_old_read_decays_below_pin_threshold():
    """没有 todo/用户点名时，十几步前的读会衰减到不钉住。"""
    items: list[Item] = [_msg("user", "看看这个文件")]
    items.append(_call("c0", "read", path="src/old.py", offset=1, limit=10))
    items.append(_out("c0", "旧内容"))
    for index in range(30):
        items.append(_call(f"g{index}", "grep", pattern="x"))
        items.append(_out(f"g{index}", "y"))
    entries = compute_heat(items, HeatConfig())
    assert entries[2].heat < HeatConfig().pin_threshold


def test_todo_weights_are_higher_for_in_progress():
    items = [
        _msg("user", "开始"),
        _call("t", "todo_write", todos=[
            {"id": "a", "content": "改 src/hot.py", "status": "in_progress"},
            {"id": "b", "content": "改 src/later.py", "status": "pending"},
        ]),
        _call("c1", "read", path="src/hot.py", offset=1, limit=5),
        _out("c1", "热"),
        _call("c2", "read", path="src/later.py", offset=1, limit=5),
        _out("c2", "冷"),
    ]
    entries = compute_heat(items, HeatConfig())
    assert entries[3].heat > entries[5].heat


def test_heat_by_path_takes_max():
    items = _hot_history()
    entries = compute_heat(items, HeatConfig())
    assert heat_by_path(entries)["src/portico/kernel/pricing.py"] >= HeatConfig().pin_threshold


# ---------- 钉住 ----------


def test_pin_keeps_call_and_result_together():
    items = _hot_history()
    entries = compute_heat(items, HeatConfig())
    pins = pin_indexes(items, entries, HeatConfig(), token_budget=100_000)
    assert {1, 2} <= pins


def test_pin_budget_caps_the_set():
    items = _hot_history()
    entries = compute_heat(items, HeatConfig())
    tight = pin_indexes(items, entries, HeatConfig(), token_budget=1)
    assert tight == set() or estimate_item_tokens(items[1]) <= 1


def test_result_targets_maps_outputs_to_calls():
    items = _hot_history()
    targets = result_targets(items)
    assert targets[2].path == "src/portico/kernel/pricing.py"


# ---------- 重复读折叠 ----------


def test_dedup_folds_identical_repeated_read():
    items = [
        _call("c1", "read", path="src/a.py", offset=10, limit=20),
        _out("c1", "同样的内容" * 20),
        _msg("assistant", "中间"),
        _call("c2", "read", path="src/a.py", offset=10, limit=20),
        _out("c2", "同样的内容" * 20),
    ]
    folded, records = dedup_repeated_reads(items, set(range(len(items))))
    assert len(records) == 1
    assert records[0]["action"] == "dedup_read"
    assert "same as #1" in folded[4].text()
    assert len(folded[4].text()) < len(items[4].text())


def test_dedup_keeps_read_when_content_changed():
    items = [
        _call("c1", "read", path="src/a.py", offset=10, limit=20),
        _out("c1", "旧内容" * 20),
        _call("c2", "read", path="src/a.py", offset=10, limit=20),
        _out("c2", "新内容" * 20),
    ]
    folded, records = dedup_repeated_reads(items, set(range(len(items))))
    assert records == []
    assert folded[3].text() == items[3].text()


def test_dedup_ignores_non_read_tools():
    items = [
        _call("c1", "bash", command="sed -n 1,5p src/a.py"),
        _out("c1", "同样的内容"),
        _call("c2", "bash", command="sed -n 1,5p src/a.py"),
        _out("c2", "同样的内容"),
    ]
    _, records = dedup_repeated_reads(items, set(range(len(items))))
    assert records == []


# ---------- 句柄 ----------


def test_handles_only_for_cold_dropped_results():
    # 先读一个冷文件，再跑二十来步让它的热度衰减下去。
    items: list[Item] = [
        _call("cx", "read", path="src/cold.py", offset=1, limit=10),
        _out("cx", "冷数据"),
    ]
    for index in range(20):
        items.append(_call(f"g{index}", "grep", pattern="x"))
        items.append(_out(f"g{index}", "y"))
    items += _hot_history()
    entries = compute_heat(items, HeatConfig())
    handles = build_handles(items, [1], entries, HeatConfig())
    assert len(handles) == 1
    assert handles[0]["path"] == "src/cold.py"
    text = render_handles(handles)
    assert "src/cold.py" in text and "crc" in text


def test_hot_result_gets_no_handle():
    items = _hot_history()
    entries = compute_heat(items, HeatConfig())
    handles = build_handles(items, [2], entries, HeatConfig())
    assert handles == []


def test_handle_count_is_capped():
    items: list[Item] = []
    for index in range(10):
        items.append(_call(f"c{index}", "read", path=f"src/f{index}.py", offset=1, limit=5))
        items.append(_out(f"c{index}", f"内容 {index}"))
    entries = compute_heat(items, HeatConfig())
    cfg = HeatConfig(max_handles=3)
    handles = build_handles(items, range(len(items)), entries, cfg)
    assert len(handles) == 3


# ---------- 账本 ----------


def test_ledger_has_task_plan_and_next_step():
    items = _hot_history()
    ledger = build_ledger(items, max_chars=900, changed_paths=["src/portico/kernel/pricing.py"])
    assert "## 任务" in ledger
    assert "继续实现" in ledger
    assert "## 已定计划（未完成）" in ledger
    assert "## 已改文件" in ledger
    assert "## 下一步" in ledger


def test_ledger_respects_max_chars():
    items = _hot_history()
    ledger = build_ledger(items, max_chars=60)
    assert len(ledger) <= 60
    assert ledger.endswith("…")


# ---------- 保留集合 ----------


def test_select_keep_set_keeps_pins_outside_tail():
    items = [_msg("user", "任务")] + [_msg("assistant", "旧" * 200) for _ in range(6)]
    items.append(_call("c1", "read", path="src/hot.py", offset=1, limit=5))
    items.append(_out("c1", "热区原文"))
    items += [_msg("assistant", "近" * 200) for _ in range(6)]
    kept, _ = select_keep_set(
        items, budget=200, keep_recent_items=2, min_kept_items=1, pins={len(items) - 7}, pin_budget=500
    )
    assert len(items) - 7 in kept, "钉住的结果必须在保留集合里"
    assert len(items) - 8 in kept, "配对的 function_call 也必须一起留下"


def test_select_keep_set_respects_budget():
    items = [_msg("assistant", "x" * 400) for _ in range(10)]
    kept, tokens = select_keep_set(items, budget=600, keep_recent_items=2, min_kept_items=1, pins=set())
    assert tokens <= 600 + estimate_item_tokens(items[0])
    assert len(kept) >= 1


def test_dropped_records_for_matches_kept_set():
    items = [_msg("assistant", "一"), _msg("assistant", "二"), _msg("assistant", "三")]
    records = dropped_records_for(items, {1})
    assert [record["index"] for record in records] == [0, 2]


def test_repeated_reads_make_a_file_hot_without_todo():
    """反复读同一个文件＝还没读明白：即使 todo 没点名，也应当热。"""
    items: list[Item] = [_msg("user", "看看实现")]
    for index in range(4):
        items.append(_call(f"r{index}", "read", path="src/portico/kernel/meter.py",
                           offset=1 + index * 10, limit=50))
        items.append(_out(f"r{index}", f"第 {index} 段实现"))
    entries = compute_heat(items, HeatConfig())
    latest = max(entries)
    assert entries[latest].heat >= HeatConfig().pin_threshold
    assert any(signal.startswith("repeat×") for signal in entries[latest].signals)


def test_single_read_does_not_reach_pin_threshold():
    """只读一次的文件不该被当成热区：否则压缩几乎不会发生。"""
    items: list[Item] = [_msg("user", "看看实现")]
    items.append(_call("r0", "read", path="src/portico/kernel/meter.py", offset=1, limit=50))
    items.append(_out("r0", "一段实现"))
    entries = compute_heat(items, HeatConfig())
    assert max(entry.heat for entry in entries.values()) < HeatConfig().pin_threshold


# ---------- 账本：数据源与跨压缩累积 ----------


class _Todo:
    def __init__(self, content: str, status: str) -> None:
        self.content = content
        self.status = status


def test_ledger_prefers_durable_state_over_history():
    """持久状态优先：items 里没有 todo_write，也要有任务/计划/决策。"""
    items = [_msg("user", "继续做分档价")]
    ledger = build_ledger(
        items,
        goal_objective="把 P2 的价目表分档做完",
        todos=[_Todo("加 tiers 选档", "in_progress"), _Todo("补迁移", "pending")],
        decisions=["tiers 按 input 长度选档，不用 min_input 字段"],
    )
    assert "把 P2 的价目表分档做完" in ledger
    assert "## 已定决策" in ledger
    assert "tiers 按 input 长度选档" in ledger
    assert "## 已定计划（未完成）" in ledger
    assert "加 tiers 选档" in ledger
    assert "## 下一步" in ledger


def test_ledger_accumulates_decisions_and_files_across_compactions():
    """上一版账本的决策与已改文件要留下来，不能每次从零重建。"""
    previous = (
        "## 任务\n把 P2 做完\n\n"
        "## 已定决策\n- 已定：价格用 Decimal，不用 float\n\n"
        "## 已改文件\n- src/portico/kernel/pricing.py"
    )
    ledger = build_ledger(
        [_msg("user", "继续")],
        previous=previous,
        decisions=["tiers 按 input 长度选档"],
    )
    assert "已定：价格用 Decimal" in ledger, "旧决策不能丢"
    assert "tiers 按 input 长度选档" in ledger, "新决策要合并进来"
    assert "src/portico/kernel/pricing.py" in ledger, "已改文件要累积"
    assert "把 P2 做完" in ledger, "任务要沿用旧账本"


def test_ledger_extracts_previous_from_checkpoint():
    """从 checkpoint 正文里能把上一版账本原样取回来。"""
    checkpoint = (
        "前面的对话已压缩。\n\n"
        "<compacted-summary>\n摘要\n</compacted-summary>\n\n"
        "<decision-ledger>\n## 任务\n把 P2 做完\n\n## 已定决策\n- 用 Decimal\n</decision-ledger>"
    )
    ledger = extract_ledger(checkpoint)
    assert ledger.startswith("## 任务")
    assert "用 Decimal" in ledger
    assert extract_ledger("没有标签") == ""

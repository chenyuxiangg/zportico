"""压缩评估器：用合成语料验证指标口径（热存活 / 被迫重读 / 编辑失败归因）。"""

from __future__ import annotations

import json

from portico.kernel.compaction_eval import (
    EvalConfig,
    aggregate,
    evaluate,
    render,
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
    assert aggregate([metrics])["turns"] == 1
    assert "tail" in variants()


def test_compare_table_renders_all_variants():
    items = _history(12)
    rows = [(config, evaluate(items, config)) for config in variants().values()]
    table = render_compare(rows)
    assert "heat" in table and "tail" in table
    assert verdict(evaluate(items, EvalConfig(window=2000)))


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

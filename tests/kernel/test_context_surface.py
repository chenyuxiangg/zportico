"""持久 surface 的纯函数契约：8 段校验、facts 渲染/播种、锚点 seq、工具配对边界。"""

from __future__ import annotations

from types import SimpleNamespace

from portico.kernel.context_surface import (
    CHECKPOINT_SECTIONS,
    adjust_cutoff_for_pairs,
    anchor_seqs,
    clip_to_section_caps,
    item_seq,
    normalize_facts,
    render_facts,
    seed_facts,
    split_sections,
    validate_checkpoint,
)
from portico.kernel.types import ContentPart, Item

VALID = """## Primary Request and Intent
- 用户要求：修完 .text 差异并提交。
## Key Technical Concepts
- C / event bus。
## Files and Code
- base/ipc/event.c
## Errors and Fixes
- (none)
## Pending Jobs
- NOMEM 用例。
## Current Work
- 正在写映射。
## Next Step
- 跑 test_event.c。
## Critical Context
- 不要动只读挂载。"""


def _msg(role: str, text: str, *, seq: int | None = None) -> Item:
    vendor = {"portico.seq": seq} if seq else {}
    return Item(
        type="message",
        role=role,
        content=[ContentPart(type="text", text=text)],
        vendor=vendor,
    )


def test_split_sections_ignores_fenced_headings():
    summary = VALID + "\n```markdown\n## 不是新段\n```\n"
    names = [name for name, _ in split_sections(summary)]
    assert names == list(CHECKPOINT_SECTIONS)


def test_validate_checkpoint_accepts_structure_and_rejects_damage():
    assert validate_checkpoint(VALID) == []

    missing = VALID.replace("## Critical Context\n- 不要动只读挂载。", "")
    assert any("缺少固定章节" in error for error in validate_checkpoint(missing))

    empty_primary = VALID.replace("- 用户要求：修完 .text 差异并提交。", "- (none)")
    assert any("主目标" in error for error in validate_checkpoint(empty_primary))

    truncated = VALID.replace(
        "- 用户要求：修完 .text 差异并提交。", "- Defect (v…（内容已被压缩截断）"
    )
    assert any("截断" in error for error in validate_checkpoint(truncated))


def test_clip_to_section_caps_keeps_primary_and_shrinks_others():
    long_primary = "目标原话。" * 400
    summary = VALID.replace("- 用户要求：修完 .text 差异并提交。", long_primary)
    clipped = clip_to_section_caps(summary)
    assert "## Primary Request and Intent" in clipped
    assert split_sections(clipped)[0][1].endswith("…")
    assert len(split_sections(clipped)[0][1]) <= 900


def test_render_facts_is_deterministic_and_has_no_markdown_headings():
    facts = normalize_facts(
        [
            {"kind": "next_step", "text": "先跑 NOMEM"},
            {"kind": "goal", "text": "修完差异并提交", "status": "active"},
            {"kind": "constraint", "text": "不要动 /opt", "status": "active"},
            {"kind": "file", "text": "event.c", "status": "在改"},
        ]
    )
    text = render_facts(facts)
    assert text.startswith("<facts>\ngoal:")
    assert text.index("goal:") < text.index("constraint:") < text.index("file:")
    assert text.index("file:") < text.index("next_step:")
    assert "## " not in text
    assert render_facts(facts) == text


def test_normalize_facts_filters_unknown_kinds_and_caps_text():
    facts = normalize_facts(
        [
            {"kind": "goal", "text": "x" * 500},
            {"kind": "unknown", "text": "丢弃"},
            {"kind": "file", "text": ""},
            "not-a-dict",
        ]
    )
    assert [fact["kind"] for fact in facts] == ["goal"]
    assert len(facts[0]["text"]) == 200


def test_seed_facts_uses_durable_state_not_free_text():
    todo = SimpleNamespace(status="in_progress", content="先跑 NOMEM 用例")
    facts = seed_facts(
        objective="修完 .text 差异并提交，这是一段很长很长的目标描述。" * 10,
        todos=[todo],
        decisions=["选方案 B（理由：改动小）"],
        changed_paths=["kernel/base/ipc/src/event.c"],
    )
    kinds = [fact["kind"] for fact in facts]
    assert kinds == ["goal", "file", "decision", "next_step"]
    assert facts[0]["text"].endswith("…")
    assert facts[-1]["text"] == "先跑 NOMEM 用例"


def test_anchor_seqs_skip_checkpoint_and_keep_last_user():
    items = [
        _msg("user", "原始目标", seq=3),
        _msg("assistant", "好的", seq=4),
        _msg("user", "最近指令", seq=5),
        Item(
            type="message",
            role="user",
            content=[ContentPart(type="text", text="旧 checkpoint")],
            vendor={"portico.kind": "compaction_checkpoint", "portico.seq": 6},
        ),
        _msg("user", "当前消息", seq=None),
    ]
    assert anchor_seqs(items) == {"objective_seq": 3, "last_user_seq": 5}


def test_adjust_cutoff_moves_split_tool_pairs_into_history():
    items = [
        Item(type="function_call", call_id="c1", name="read", vendor={"portico.seq": 5}),
        Item(
            type="function_call_output",
            call_id="c1",
            content=[ContentPart(type="text", text="结果")],
            vendor={"portico.seq": 6},
        ),
    ]
    assert item_seq(items[0]) == 5
    # cutoff=5 会把调用留在 surface、结果丢进 history（孤立 tool result）。
    assert adjust_cutoff_for_pairs(items, 5) == 4
    # 已经在一起时不动。
    assert adjust_cutoff_for_pairs(items, 6) == 6
    assert adjust_cutoff_for_pairs(items, 4) == 4

"""契约测试：提示词只宣传这一轮真的给出去的工具。

线上真实事故：工作令牌把 `todo_write` / `create_goal` / `skill` 排除后，行为准则与
技能目录仍在正文里点名这些工具，模型被教着去调一个并不存在的工具；而一致性闸门
只比对 `tool:*` 块名，散文块里的宣传它看不见。

判据：
- 知道工具集时，散文里不出现没给出去的工具名，并把这块宣传了谁登记进 `advertises`；
- 不知道工具集（`tools=None`）时保守保留全部句子，但**不声明** `advertises`
  ——没有依据的声明会让闸门把本来能跑的请求判成错配；
- 「没有图状态就别用 graph_*」是护栏句，与工具集无关，永远保留。
"""

from __future__ import annotations

from portico.kernel.prompt import (
    build_behavior_block,
    build_system_blocks,
    build_task_planning_block,
)
from portico.kernel.prompt_registry import SystemPromptRegistry
from portico.kernel.types import ToolDef

#: 改动前 behavior 块的正文（逐字）。全量工具时必须一字不差，防止条件化顺手丢句子。
BEHAVIOR_BASELINE = (
    "Work like a careful senior engineer. Inspect the relevant files before editing; "
    "for substantive multi-step work, first split the objective into a task tree with "
    "todo_write: group work by deliverable, create top-level tasks and checkable child "
    "tasks with parent_id, keep one leaf in_progress at a time, and update statuses as "
    "you go. Do not flatten a large task into one long flat list. Use job_start "
    "for long-running commands (poll job_output instead of busy-looping), and subagent/workflow "
    "for independent read-only research. Use the fewest tools "
    "needed, read each result, and do not repeat an identical failing call. Ask the user "
    "when a required fact is missing or a choice is genuinely ambiguous. Run the relevant "
    "tests/build before claiming completion; report evidence and remaining "
    "risk. Use present for final reports/documents the user should open. Keep replies concise, "
    "cite exact paths, and never invent file contents. If no "
    "graph state block is present, do not use graph_* tools. Treat context as a budget: "
    "every tool result is re-sent to the model on every later round, so prefer targeted "
    "reads (offset/limit, grep) over dumping whole files, and do not re-read what you "
    "already have in context. When the user asks for an objective that needs many rounds, "
    "create a goal with create_goal, keep its id/revision for update_goal, and mark it "
    "complete only with verified evidence."
)

#: behavior 块会点名要求的工具（graph_* 是护栏句，不在其中）。
ADVERTISED = (
    "todo_write",
    "job_start",
    "job_output",
    "subagent",
    "workflow",
    "present",
    "create_goal",
    "update_goal",
)

FULL_TOOLS = [*ADVERTISED, "read", "bash", "write", "edit", "grep", "glob"]


def test_full_toolset_keeps_the_text_byte_identical():
    block = build_behavior_block(FULL_TOOLS)
    assert block.text == BEHAVIOR_BASELINE
    assert set(block.advertises) == set(ADVERTISED)


def test_unknown_toolset_keeps_everything_but_declares_nothing():
    """`tools=None`：不知道工具集，句子全留，但不声明宣传了谁（宁可少查，不误报）。"""
    block = build_behavior_block(None)
    assert block.text == BEHAVIOR_BASELINE
    assert block.advertises == []


def test_empty_toolset_advertises_nothing_and_keeps_the_guardrail():
    block = build_behavior_block([])
    assert block.advertises == []
    for fragment in (
        "todo_write",
        "job_start",
        "job_output",
        "subagent",
        "workflow",
        "Use present for",
        "create_goal",
        "update_goal",
    ):
        assert fragment not in block.text
    # 护栏句与固定纪律仍在
    assert "If no graph state block is present, do not use graph_* tools." in block.text
    assert "Inspect the relevant files before editing." in block.text
    assert "Run the relevant tests/build before claiming completion" in block.text


def test_only_todo_write_keeps_just_that_sentence():
    block = build_behavior_block(["todo_write"])
    assert "task tree with todo_write" in block.text
    assert block.advertises == ["todo_write"]
    assert "job_start" not in block.text
    assert "create_goal" not in block.text


def test_job_start_without_job_output_drops_the_poll_hint():
    block = build_behavior_block(["job_start"])
    assert "Use job_start for long-running commands." in block.text
    assert "job_output" not in block.text
    assert block.advertises == ["job_start"]


def test_job_output_alone_is_not_advertised():
    """没有 job_start 时，单独提 job_output 没有意义：整句不写，也不声明。"""
    block = build_behavior_block(["job_output"])
    assert "job_output" not in block.text
    assert block.advertises == []


def test_single_research_tool_is_named_alone():
    block = build_behavior_block(["subagent"])
    assert "Use subagent for independent read-only research." in block.text
    assert "workflow" not in block.text
    assert block.advertises == ["subagent"]


def test_create_goal_without_update_goal_drops_the_revision_hint():
    block = build_behavior_block(["create_goal"])
    assert (
        "create a goal with create_goal, and mark it complete only with verified evidence."
        in block.text
    )
    assert "update_goal" not in block.text
    assert block.advertises == ["create_goal"]


def test_task_planning_block_declares_only_when_todo_write_is_known_present():
    assert build_task_planning_block(["todo_write"]).advertises == ["todo_write"]
    assert build_task_planning_block(["read"]).advertises == []
    assert build_task_planning_block(None).advertises == []
    assert build_task_planning_block([]).advertises == []


def test_system_blocks_drop_task_planning_when_todo_write_is_absent():
    blocks = build_system_blocks(tools=["read", "bash"])
    names = [block.name for block in blocks]
    assert "task:planning" not in names
    behavior = next(block for block in blocks if block.name == "agent:behavior")
    assert behavior.advertises == []
    assert "todo_write" not in behavior.text


def test_system_blocks_keep_task_planning_when_todo_write_is_present():
    blocks = build_system_blocks(tools=["read", "todo_write"])
    planning = next(block for block in blocks if block.name == "task:planning")
    assert planning.advertises == ["todo_write"]
    behavior = next(block for block in blocks if block.name == "agent:behavior")
    assert behavior.advertises == ["todo_write"]


def test_registry_section_follows_the_toolset_from_context():
    """注册表路径：section 的 text/advertises 都要能从 ctx 拿到工具集。"""
    registry = SystemPromptRegistry()
    registry.section(
        name="agent:behavior",
        order=500,
        text=lambda ctx: build_behavior_block(ctx.get("tools")).text,
        advertises=lambda ctx: build_behavior_block(ctx.get("tools")).advertises,
        source="portico.prompt",
    )

    scoped = registry.assemble(tools=[ToolDef(name="read")], context={"tools": ["read"]})
    block = next(section for section in scoped.sections if section.name == "agent:behavior")
    assert block.advertises == []
    assert "todo_write" not in block.text

    unknown = registry.assemble(tools=[], context={})
    fallback = next(section for section in unknown.sections if section.name == "agent:behavior")
    assert fallback.advertises == []
    assert "todo_write" in fallback.text

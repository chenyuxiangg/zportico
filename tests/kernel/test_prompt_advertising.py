"""契约测试：提示词只宣传这一轮真的给出去的工具。

线上真实事故：工作令牌把 `todo_write` / `create_goal` / `skill` 排除后，行为准则与
技能目录仍在正文里点名这些工具，模型被教着去调一个并不存在的工具；而一致性闸门
只比对 `tool:*` 块名，散文块里的宣传它看不见。

判据：
- 知道工具集时，散文里不出现没给出去的工具名，并把每块宣传了谁登记进 `advertises`；
- 不知道工具集（`tools=None`）时保守保留全部片段，但**不声明** `advertises`
  ——没有依据的声明会让闸门把本来能跑的请求判成错配。
"""

from __future__ import annotations

from portico.kernel.prompt import (
    BEHAVIOR_RULES,
    behavior_rule_applies,
    build_behavior_blocks,
    build_system_blocks,
)
from portico.kernel.prompt_registry import SystemPromptRegistry
from portico.kernel.types import ToolDef

#: 行为片段会点名要求的工具（graph_* 是护栏句，不在其中）。
ADVERTISED = (
    "todo_write",
    "job_start",
    "job_output",
    "job_kill",
    "subagent",
    "workflow",
    "present",
    "create_goal",
    "update_goal",
)

FULL_TOOLS = [*ADVERTISED, "read", "bash", "write", "edit", "grep", "glob", "graph_advance"]


def _by_name(blocks):
    return {block.name: block for block in blocks}


def test_full_toolset_keeps_every_fragment_and_declares_what_it_names():
    blocks = _by_name(build_behavior_blocks(FULL_TOOLS))
    assert {rule.name for rule in BEHAVIOR_RULES} <= set(blocks)
    declared: set[str] = set()
    for block in blocks.values():
        declared.update(block.advertises)
    assert declared == set(ADVERTISED)


def test_unknown_toolset_keeps_everything_but_declares_nothing():
    """`tools=None`：不知道工具集，片段全留，但不声明宣传了谁（宁可少查，不误报）。"""
    blocks = build_behavior_blocks(None)
    assert [block.name for block in blocks] == [rule.name for rule in BEHAVIOR_RULES]
    assert all(block.advertises == [] for block in blocks)


def test_empty_toolset_keeps_only_the_core_discipline():
    blocks = _by_name(build_behavior_blocks([]))
    assert set(blocks) == {"agent:behavior"}
    core = blocks["agent:behavior"]
    assert core.advertises == []
    for name in ADVERTISED:
        assert name not in core.text
    assert "Inspect the relevant files before editing." in core.text
    assert "Run the relevant tests/build before claiming completion" in core.text


def test_each_fragment_only_appears_with_its_tools():
    todo = _by_name(build_behavior_blocks(["todo_write"]))
    assert todo["behavior:task-tree"].advertises == ["todo_write"]
    assert "job_start" not in todo["behavior:task-tree"].text

    jobs = _by_name(build_behavior_blocks(["job_start", "job_output", "job_kill"]))
    assert jobs["behavior:jobs"].advertises == ["job_start", "job_output", "job_kill"]

    # requires_all：缺 job_output / job_kill 就不写整段，而不是写半句。
    assert "behavior:jobs" not in _by_name(build_behavior_blocks(["job_start"]))

    goals = _by_name(build_behavior_blocks(["create_goal", "update_goal"]))
    assert goals["behavior:goals"].advertises == ["create_goal", "update_goal"]
    assert "behavior:goals" not in _by_name(build_behavior_blocks(["create_goal"]))


def test_graph_guard_only_when_graph_tools_are_present():
    assert "behavior:graph" in _by_name(build_behavior_blocks(["graph_advance"]))
    assert "behavior:graph" not in _by_name(build_behavior_blocks(["read"]))


def test_system_blocks_never_name_tools_that_were_not_provided():
    blocks = build_system_blocks(tools=["read", "bash"])
    text = "\n".join(block.text for block in blocks)
    for name in ADVERTISED:
        assert name not in text
    # 没有专用 guidance 的工具不再复读通用模板。
    assert not any(block.name == "tool:generic" for block in blocks)


def test_registry_drops_fragments_and_declarations_for_absent_tools():
    """注册表路径：when 与 advertises 都要能从 ctx 拿到工具集（与内核注册方式一致）。"""
    registry = SystemPromptRegistry()
    for rule in BEHAVIOR_RULES:
        registry.section(
            name=rule.name,
            order=rule.order,
            text=rule.text,
            source="portico.prompt",
            when=lambda ctx, rule=rule: behavior_rule_applies(
                rule,
                None if not ctx.get("tools_known") else ctx.get("tool_names", set()),
            ),
            advertises=lambda ctx, rule=rule: (
                list(rule.advertises) if ctx.get("tools_known") else []
            ),
        )

    scoped = registry.assemble(tools=[ToolDef(name="read")], context={})
    assert {section.name for section in scoped.sections} == {"agent:behavior"}
    assert scoped.sections[0].advertises == []

    unknown = registry.assemble(tools=None, context={})
    assert [section.name for section in unknown.sections] == [rule.name for rule in BEHAVIOR_RULES]
    assert all(section.advertises == [] for section in unknown.sections)

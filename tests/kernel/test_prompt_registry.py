"""DSH 式 system prompt registry 契约。"""

from __future__ import annotations

import pytest

from portico.kernel.prompt_registry import TOOL_ORDER_REST, SystemPromptRegistry
from portico.kernel.types import SystemBlock, ToolDef


def test_sections_render_in_order_and_variables():
    registry = SystemPromptRegistry()
    registry.section(name="b", order=20, text="model={{model}}")
    registry.section(name="a", order=10, text="hello")
    registry.variable("model", lambda ctx: ctx.get("model"))
    assembly = registry.assemble(context={"model": "m1"})
    assert [block.name for block in assembly.sections] == ["a", "b"]
    assert assembly.sections[1].text == "model=m1"


def test_duplicate_section_fails_loud():
    registry = SystemPromptRegistry()
    registry.section(name="x", order=1, text="a")
    with pytest.raises(ValueError):
        registry.section(name="x", order=2, text="b")


def test_complete_section_replaces_whole_prompt():
    registry = SystemPromptRegistry()
    registry.section(name="default", order=1, text="default")
    registry.section(name="complete", order=2, text="only this", complete=True)
    assembly = registry.assemble()
    assert [block.text for block in assembly.sections] == ["only this"]


def test_waterfall_can_transform_assembly():
    registry = SystemPromptRegistry()
    registry.section(name="x", order=1, text="x")

    def upper(assembly, _ctx):
        return type(assembly)(
            sections=[SystemBlock(name=b.name, order=b.order, text=b.text.upper()) for b in assembly.sections],
            tools=assembly.tools,
        )

    registry.transform(upper)
    assert registry.assemble().sections[0].text == "X"


def test_tool_order_applied_and_unknown_fails_loud():
    registry = SystemPromptRegistry()
    registry.set_tool_order(["read", "edit", TOOL_ORDER_REST])
    tools = [ToolDef(name="edit"), ToolDef(name="bash"), ToolDef(name="read")]
    assert [tool.name for tool in registry.assemble(tools=tools).tools] == ["read", "edit", "bash"]
    with pytest.raises(ValueError):
        registry.set_tool_order([TOOL_ORDER_REST, TOOL_ORDER_REST])
    with pytest.raises(ValueError):
        registry.assemble(tools=[ToolDef(name="read")])

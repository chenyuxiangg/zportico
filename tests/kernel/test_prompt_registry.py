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


def test_section_when_receives_tool_context():
    registry = SystemPromptRegistry()
    registry.section(name="always", order=1, text="always")
    registry.section(
        name="read-only",
        order=2,
        text="read-only",
        when=lambda ctx: "read" in ctx["tool_names"],
    )
    assert [b.name for b in registry.assemble(tools=[ToolDef(name="read")]).sections] == [
        "always",
        "read-only",
    ]
    assert [b.name for b in registry.assemble(tools=[ToolDef(name="bash")]).sections] == [
        "always"
    ]


def test_tool_sections_follow_request_tool_set():
    """MCP 等第三方 tool:* 段不能宣传本次请求里没有的工具。"""
    registry = SystemPromptRegistry()
    registry.section(name="tool:read", order=1, text="read")
    registry.section(name="tool:mcp__svc__write", order=2, text="mcp write")
    assembly = registry.assemble(tools=[ToolDef(name="read")])
    assert [b.name for b in assembly.sections] == ["tool:read"]
    # tools=None 表示调用方不知道工具集：保持旧的“全发”语义。
    assert len(registry.assemble().sections) == 2


def test_kernel_default_behavior_sections_respect_tool_set():
    from portico.kernel.config import KernelConfig
    from portico.kernel.kernel import Kernel

    kernel = Kernel(KernelConfig())
    names = {b.name for b in kernel.system_prompt.assemble(tools=[ToolDef(name="read")]).sections}
    assert "agent:behavior" in names
    assert "behavior:task-tree" not in names
    assert "behavior:present" not in names

    names = {
        b.name
        for b in kernel.system_prompt.assemble(tools=[ToolDef(name="todo_write")]).sections
    }
    assert "behavior:task-tree" in names


def test_kernel_dev_section_follows_workspace(tmp_path):
    from portico.kernel.config import KernelConfig
    from portico.kernel.kernel import Kernel

    repo = tmp_path / "repo"
    (repo / "src" / "portico").mkdir(parents=True)
    (repo / "src" / "portico" / "version.py").write_text('__version__ = "0.0.0"\n')
    kernel = Kernel(KernelConfig())
    names = {
        b.name
        for b in kernel.system_prompt.assemble(
            tools=[ToolDef(name="read")], context={"workspace": str(repo)}
        ).sections
    }
    assert "portico:web-dev" in names

    names = {
        b.name
        for b in kernel.system_prompt.assemble(
            tools=[ToolDef(name="read")], context={"workspace": str(tmp_path / "other")}
        ).sections
    }
    assert "portico:web-dev" not in names

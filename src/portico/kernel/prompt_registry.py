"""DSH 式 system prompt registry。

提供 section/order、变量、complete、toolOrder 与 assemble waterfall 的最小实现。
默认 section（identity/persona/source/surface）由 Kernel 注册，工具插件通过
`ctx.system_prompt.section(...)` 自注册 guidance。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .types import SystemBlock, ToolDef

_VAR = re.compile(r"\{\{([a-z][a-z0-9_]*)\}\}")
TOOL_ORDER_REST = "<unlisted-tools>"


@dataclass
class Section:
    name: str
    order: int
    text: str | Callable[[dict[str, Any]], str]
    complete: bool = False
    source: str | None = None


@dataclass
class PromptAssembly:
    sections: list[SystemBlock] = field(default_factory=list)
    tools: list[ToolDef] = field(default_factory=list)


class SystemPromptRegistry:
    def __init__(self) -> None:
        self._sections: dict[str, Section] = {}
        self._variables: dict[str, Callable[[dict[str, Any]], str | None]] = {}
        self._transforms: list[Callable[[PromptAssembly, dict[str, Any]], PromptAssembly]] = []
        self._tool_order: list[str] | None = None

    # ---------- registration ----------

    def section(
        self,
        *,
        name: str,
        order: int,
        text: str | Callable[[dict[str, Any]], str],
        complete: bool = False,
        source: str | None = None,
    ) -> None:
        if name in self._sections:
            raise ValueError(f"prompt section {name!r} already registered")
        self._sections[name] = Section(
            name=name, order=order, text=text, complete=complete, source=source
        )

    def variable(self, name: str, provider: Callable[[dict[str, Any]], str | None]) -> None:
        if not _VAR.fullmatch("{{" + name + "}}"):
            raise ValueError(f"invalid prompt variable {name!r}")
        self._variables[name] = provider

    def transform(
        self, fn: Callable[[PromptAssembly, dict[str, Any]], PromptAssembly]
    ) -> None:
        self._transforms.append(fn)

    def set_tool_order(self, order: list[str]) -> None:
        if order.count(TOOL_ORDER_REST) != 1:
            raise ValueError(f"toolOrder must contain {TOOL_ORDER_REST!r} exactly once")
        if len(set(order)) != len(order):
            raise ValueError("toolOrder contains duplicates")
        self._tool_order = list(order)

    # ---------- assembly ----------

    def _render(self, text: str, variables: dict[str, str]) -> str:
        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in variables or variables[name] is None:
                raise ValueError(f"unknown prompt variable {{{{{name}}}}}")
            return str(variables[name])

        return _VAR.sub(replace, text)

    def assemble(
        self,
        *,
        tools: list[ToolDef] | None = None,
        context: dict[str, Any] | None = None,
    ) -> PromptAssembly:
        ctx = dict(context or {})
        variables: dict[str, str] = {}
        for name, provider in self._variables.items():
            value = provider(ctx)
            if value is not None:
                variables[name] = str(value)
        definitions = sorted(
            self._sections.values(), key=lambda section: (section.order, section.name)
        )
        complete = [section for section in definitions if section.complete]
        if len(complete) > 1:
            raise ValueError("multiple complete prompt sections are active")
        ordered_tools = self.order_tools(tools or [])
        selected = complete if complete else definitions
        blocks: list[SystemBlock] = []
        for section in selected:
            raw = section.text(ctx) if callable(section.text) else section.text
            rendered = self._render(raw, variables)
            if rendered.strip():
                blocks.append(
                    SystemBlock(
                        name=section.name,
                        order=section.order,
                        text=rendered,
                        source=section.source,
                    )
                )
        # 插件没有为某个工具注册 section 时，仍给一个最小 generic section；
        # 工具自己的 section 由工具插件通过 ctx.system_prompt.section 注册。
        if not complete:
            known = {block.name for block in blocks}
            for index, tool in enumerate(ordered_tools):
                name = f"tool:{tool.name}"
                if name in known:
                    continue
                blocks.append(
                    SystemBlock(
                        name=name,
                        order=1000 + index,
                        text=(
                            f"## {tool.name}\n"
                            "Use this tool only when it is the most direct way to make verified progress; "
                            "inspect its result before repeating the call."
                        ),
                        source="portico.prompt.generic",
                    )
                )
            blocks.sort(key=lambda block: (block.order, block.name))
        assembly = PromptAssembly(sections=blocks, tools=ordered_tools)
        for fn in self._transforms:
            assembly = fn(assembly, ctx)
        return assembly

    def order_tools(self, tools: list[ToolDef]) -> list[ToolDef]:
        if self._tool_order is None:
            return sorted(tools, key=lambda tool: tool.name)
        index = self._tool_order.index(TOOL_ORDER_REST)
        listed = [name for name in self._tool_order if name != TOOL_ORDER_REST]
        by_name = {tool.name: tool for tool in tools}
        unknown = [name for name in listed if name not in by_name]
        if unknown:
            raise ValueError(f"toolOrder lists unregistered tools: {unknown}")
        rest = sorted(
            [tool for tool in tools if tool.name not in set(listed)],
            key=lambda tool: tool.name,
        )
        ordered = [by_name[name] for name in listed]
        ordered[index:index] = rest
        return ordered


__all__ = ["PromptAssembly", "Section", "SystemPromptRegistry", "TOOL_ORDER_REST"]

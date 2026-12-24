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
    #: 这块散文点名宣传的工具名（可随 ctx 变化）；闸门据此判「宣传了但请求里没有」。
    advertises: list[str] | Callable[[dict[str, Any]], list[str]] | None = None
    #: 可选的装配条件；ctx 里带 tools / tool_names / tools_known。
    when: Callable[[dict[str, Any]], bool] | None = None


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
        advertises: list[str] | Callable[[dict[str, Any]], list[str]] | None = None,
        when: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        if name in self._sections:
            raise ValueError(f"prompt section {name!r} already registered")
        self._sections[name] = Section(
            name=name,
            order=order,
            text=text,
            complete=complete,
            source=source,
            advertises=advertises,
            when=when,
        )

    def drop_source(self, source: str) -> list[str]:
        """摘掉某个来源注册的全部 section，返回被摘掉的名字。

        插件重载（`Kernel.reload_plugin`）会重跑 setup，而 section 名不能重复注册：
        没有这一步，重载只能静默失败或保留旧正文。声明式资产（如 MCP 工具提示词）
        在重载前先按来源清空，才能反映注册表的最新内容。
        """
        removed = [name for name, section in self._sections.items() if section.source == source]
        for name in removed:
            del self._sections[name]
        return removed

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
        ordered_tools = self.order_tools(tools or [])
        tool_names = {tool.name for tool in ordered_tools}
        # `tools=None` 表示调用方不知道工具集（旧调用/纯 section 测试）；
        # 这时不做工具过滤，保持兼容。传空列表则表示「明确没有工具」。
        ctx["tools"] = ordered_tools
        ctx["tool_names"] = tool_names
        ctx["tools_known"] = tools is not None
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
        selected = complete if complete else definitions
        blocks: list[SystemBlock] = []
        for section in selected:
            if section.when is not None and not section.when(ctx):
                continue
            # 第三方（MCP）按工具注册的 section 必须跟本次请求的工具集同源：
            # 工具被会话访问策略过滤掉时，不能继续在提示词里宣传它。
            if tools is not None and section.name.startswith("tool:"):
                if section.name[len("tool:") :] not in tool_names:
                    continue
            raw = section.text(ctx) if callable(section.text) else section.text
            rendered = self._render(raw, variables)
            if rendered.strip():
                advertised = section.advertises
                if callable(advertised):
                    advertised = advertised(ctx)
                blocks.append(
                    SystemBlock(
                        name=section.name,
                        order=section.order,
                        text=rendered,
                        source=section.source,
                        advertises=list(advertised or []),
                    )
                )
        # 工具 guidance 以 ToolDef.description 为准；只有第三方（如 MCP）
        # 显式注册 tool:* section 时才额外注入，避免同一工具信息说两遍。
        if not complete:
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

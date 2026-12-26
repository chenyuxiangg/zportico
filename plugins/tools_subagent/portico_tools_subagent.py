"""tools.subagent：独立上下文的只读子 agent。

子请求复用 Kernel.stream_chat，工具只开放 read/glob/grep，避免嵌套审批与写入。
"""
from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from portico.kernel.prompt import build_prompt_plan, resolve_approval_mode
from portico.kernel.tooling import ToolResult, ToolSpec
from portico.kernel.types import (
    CanonicalRequest,
    ContentPart,
    Item,
    RequestContext,
    SamplingParams,
    ToolDef,
)
from portico.sdk import PluginBase

PLUGIN_ID = "tools.subagent"
READONLY_TOOLS = ("read", "glob", "grep")
WRITE_TOOLS = ("write", "edit")


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timeout_s: float = 180.0


class SubagentProvider:
    plugin_id = PLUGIN_ID

    def __init__(self, config: Config, runtime: Any) -> None:
        self._cfg = config
        self._runtime = runtime

    def _default_model(self) -> str:
        """`agent.subagent_model`：调用参数缺省时子代理使用的模型。

        读运行时配置而不是插件配置，设置页改完不需要重载本插件（下一轮
        `execute` 就会读到新值）。拿不到配置时退回空串，仍由模型注册表的
        `routing.default` 兜底。
        """
        config = getattr(self._runtime, "config", None)
        agent = getattr(config, "agent", None)
        return str(getattr(agent, "subagent_model", "") or "").strip()

    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="subagent",
                description=(
                    "Run an independent, read-only subagent with its own context. Use for focused "
                    "research or analysis that would pollute the main conversation; returns its final text."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "prompt": {"type": "string"},
                        "model": {
                            "type": "string",
                            "description": (
                                "LLM alias (e.g. `smart`), `provider/model`, or a bare model id. "
                                "Omit it to use the configured subagent default."
                            ),
                        },
                        "allow_write": {"type": "boolean"},
                    },
                    "required": ["prompt"],
                    "additionalProperties": False,
                },
                # 一次人工审批换子 agent 的写权限（仅 write/edit，不含 bash）
                requires_approval=True,
                timeout_s=self._cfg.timeout_s,
                provider=PLUGIN_ID,
            )
        ]

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        if name != "subagent":
            raise KeyError(f"未知 subagent 工具：{name}")
        ctx = context or {}
        prompt = str(arguments.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("prompt 不能为空")
        workspace = str(ctx.get("workspace") or "") or None
        child_id = f"sub_{uuid4().hex[:12]}"
        # 只提供只读工具定义，避免子 agent 触发审批/写入/递归。
        tool_runtime = self._runtime.capabilities.require("tool_runtime")
        try:
            candidates = tool_runtime.list_tools(str(ctx.get("session_id") or ""))
        except TypeError:  # 兼容无参 list_tools 的外部运行时
            candidates = tool_runtime.list_tools()
        available = {spec.name: spec for spec in candidates}
        allow_write = bool(arguments.get("allow_write"))
        selected = (*READONLY_TOOLS, *WRITE_TOOLS) if allow_write else READONLY_TOOLS
        tool_defs = [
            ToolDef(
                name=spec.name,
                description=spec.description,
                parameters=spec.parameters,
                requires_approval=False,
                vendor={"provider": spec.provider},
            )
            for name in selected
            if (spec := available.get(name)) is not None
        ]
        plan = build_prompt_plan(
            workspace=workspace,
            tools=[tool.name for tool in tool_defs],
            approval_mode=resolve_approval_mode(
                self._runtime, str(ctx.get("session_id") or "")
            ),
            # 子请求的 write/edit 已由外层审批换过 grant，工具本身不再要求审批。
            approval_tools=[],
        )
        items = [
            *plan.context_items,
            Item(type="message", role="user", content=[ContentPart(type="text", text=prompt)]),
        ]
        metadata = {"workspace": workspace, "subagent": True} if workspace else {"subagent": True}
        req = CanonicalRequest(
            id=child_id,
            trace_id=child_id,
            conversation_id=f"{ctx.get('session_id', '')}/subagent/{child_id}",
            model=str(arguments.get("model") or "").strip() or self._default_model(),
            items=items,
            tools=tool_defs,
            params=SamplingParams(),
            stream=True,
            metadata=metadata,
            system_blocks=plan.system_blocks,
        )
        rc = RequestContext(
            request_id=child_id,
            trace_id=child_id,
            conversation_id=req.conversation_id,
            client="subagent",
            endpoint="subagent",
        )
        if allow_write:
            # 子请求审批归属很难回主 UI；这里用一次显式 subagent 审批换取
            # 该 child session 的 write/edit grant（不含 bash）。
            for tool_name in WRITE_TOOLS:
                tool_runtime.grant(req.conversation_id, tool_name)
        chunks: list[str] = []
        try:
            async with asyncio.timeout(self._cfg.timeout_s):
                async for event in self._runtime.stream_chat(req, rc):
                    if event.type == "text.delta" and event.text:
                        chunks.append(event.text)
                    elif event.type == "error":
                        raise ValueError(event.message or "subagent 模型调用失败")
        except TimeoutError:
            raise ValueError(f"subagent 超过 {self._cfg.timeout_s:g} 秒") from None
        text = "".join(chunks).strip()
        if not text:
            raise ValueError("subagent 没有返回文本")
        return ToolResult(
            value=text,
            meta={"subagent_id": child_id, "tools": [tool.name for tool in tool_defs]},
        )


class Plugin(PluginBase):
    config_model = Config

    def __init__(self) -> None:
        self._provider: SubagentProvider | None = None

    async def setup(self, ctx: Any) -> None:
        self._provider = SubagentProvider(ctx.config, ctx.runtime)
        ctx.capabilities.provide("tool_provider", self._provider, priority=46)

    async def teardown(self) -> None:
        self._provider = None


__all__ = ["Config", "Plugin", "SubagentProvider"]

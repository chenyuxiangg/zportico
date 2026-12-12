"""tools.workflow：声明式步骤编排。

当前版本是安全的顺序工作流：每步一个独立只读子 agent，不做任意 JS 执行。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from portico.kernel.prompt import build_prompt_plan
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

PLUGIN_ID = "tools.workflow"
READONLY_TOOLS = ("read", "glob", "grep")


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timeout_s: float = 300.0
    max_steps: int = 12


class WorkflowProvider:
    plugin_id = PLUGIN_ID

    def __init__(self, config: Config, runtime: Any) -> None:
        self._cfg = config
        self._runtime = runtime

    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="workflow",
                description=(
                    "Run a declarative multi-step workflow. Each step uses an independent read-only "
                    "subagent; steps run in order and their outputs are returned as JSON."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "steps": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "prompt": {"type": "string"},
                                    "model": {"type": "string"},
                                },
                                "required": ["id", "prompt"],
                                "additionalProperties": False,
                            },
                        }
                    },
                    "required": ["steps"],
                    "additionalProperties": False,
                },
                requires_approval=False,
                timeout_s=self._cfg.timeout_s,
                provider=PLUGIN_ID,
            )
        ]

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        if name != "workflow":
            raise KeyError(f"未知 workflow 工具：{name}")
        steps = arguments.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError("steps 必须是非空数组")
        if len(steps) > self._cfg.max_steps:
            raise ValueError(f"workflow 最多 {self._cfg.max_steps} 步")
        ctx = context or {}
        workspace = str(ctx.get("workspace") or "") or None
        session_id = str(ctx.get("session_id") or "")
        tool_runtime = self._runtime.capabilities.require("tool_runtime")
        available = {spec.name: spec for spec in tool_runtime.list_tools()}
        tool_defs = [
            ToolDef(
                name=spec.name,
                description=spec.description,
                parameters=spec.parameters,
                requires_approval=False,
                vendor={"provider": spec.provider},
            )
            for name in READONLY_TOOLS
            if (spec := available.get(name)) is not None
        ]
        outputs: list[dict[str, Any]] = []
        async with asyncio.timeout(self._cfg.timeout_s):
            for raw in steps:
                if not isinstance(raw, dict):
                    raise ValueError("step 必须是对象")
                step_id = str(raw.get("id") or "").strip()
                prompt = str(raw.get("prompt") or "").strip()
                if not step_id or not prompt:
                    raise ValueError("每个 step 需要 id 和 prompt")
                plan = build_prompt_plan(workspace=workspace, tools=[t.name for t in tool_defs])
                child_id = f"wf_{uuid4().hex[:10]}"
                req = CanonicalRequest(
                    id=child_id,
                    trace_id=child_id,
                    conversation_id=f"{session_id}/workflow/{step_id}/{child_id}",
                    model=str(raw.get("model") or ""),
                    items=[
                        *plan.context_items,
                        Item(type="message", role="user", content=[ContentPart(type="text", text=prompt)]),
                    ],
                    tools=tool_defs,
                    params=SamplingParams(),
                    stream=True,
                    metadata={"workspace": workspace, "workflow": True} if workspace else {"workflow": True},
                    system_blocks=plan.system_blocks,
                )
                rc = RequestContext(
                    request_id=child_id,
                    trace_id=child_id,
                    conversation_id=req.conversation_id,
                    client="workflow",
                    endpoint="workflow",
                )
                chunks: list[str] = []
                async for event in self._runtime.stream_chat(req, rc):
                    if event.type == "text.delta" and event.text:
                        chunks.append(event.text)
                    elif event.type == "error":
                        raise ValueError(f"workflow step {step_id} 失败：{event.message}")
                outputs.append({"id": step_id, "output": "".join(chunks).strip()})
        return ToolResult(
            value=json.dumps({"steps": outputs}, ensure_ascii=False),
            meta={"steps": outputs, "count": len(outputs)},
        )


class Plugin(PluginBase):
    config_model = Config

    def __init__(self) -> None:
        self._provider: WorkflowProvider | None = None

    async def setup(self, ctx: Any) -> None:
        self._provider = WorkflowProvider(ctx.config, ctx.runtime)
        ctx.capabilities.provide("tool_provider", self._provider, priority=47)

    async def teardown(self) -> None:
        self._provider = None


__all__ = ["Config", "Plugin", "WorkflowProvider"]

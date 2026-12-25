"""独立 tool-result pruner：压缩触发后削减超长工具输出。

对齐 DSH compaction-tool-result-pruner：只改文本内容，不调用模型，
不拆散 function_call / function_call_output 配对。完整原文仍在 session log。

比 DSH 多一步「热区豁免」：调用方传入每条结果的热度时，热度达到阈值的
结果整段保留——压缩把「正在照着我改的那段代码」裁掉，比留着它贵得多。
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from portico.sdk import ContentPart, Item, PluginBase

MARKER = "\n\n[... tool result middle pruned ...]\n\n"


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    threshold_chars: int = 8192
    head_chars: int = 4096
    tail_chars: int = 1024


class ToolResultPruner:
    def __init__(self, config: Config) -> None:
        self._cfg = config

    def prune(
        self,
        items: list[Item],
        *,
        heat: dict[int, float] | None = None,
        hot_threshold: float = 0.0,
    ) -> tuple[list[Item], list[dict[str, Any]]]:
        """按预算修剪；`heat` 达到 `hot_threshold` 的结果不动。"""
        result = list(items)
        records: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            if item.type != "function_call_output":
                continue
            if heat and hot_threshold > 0 and heat.get(index, 0.0) >= hot_threshold:
                # 热区豁免：下一步要照着改的原文不能在这里被剪成头尾。
                continue
            text_parts = [part for part in item.content if part.type == "text" and part.text]
            total = sum(len(part.text or "") for part in text_parts)
            if total <= self._cfg.threshold_chars:
                continue
            head_left = max(0, self._cfg.head_chars)
            tail_left = max(0, self._cfg.tail_chars)
            new_parts: list[ContentPart] = []
            for part in item.content:
                if part.type != "text" or not part.text:
                    new_parts.append(part)
                    continue
                raw = part.text
                head = raw[:head_left] if head_left > 0 else ""
                tail = raw[-tail_left:] if tail_left > 0 else ""
                head_left = max(0, head_left - len(head))
                tail_left = max(0, tail_left - len(tail))
                new_parts.append(part.model_copy(update={"text": head + MARKER + tail}))
            result[index] = item.model_copy(update={"content": new_parts})
            records.append(
                {
                    "action": "prune_tool_result",
                    "index": index,
                    "type": item.type,
                    "role": item.role,
                    "name": item.name,
                    "call_id": item.call_id,
                    "chars_before": total,
                    "chars_after": len(head + MARKER + tail)
                    if text_parts
                    else len(MARKER),
                }
            )
        return result, records


class Plugin(PluginBase):
    config_model = Config

    def __init__(self) -> None:
        self._pruner: ToolResultPruner | None = None

    async def setup(self, ctx: Any) -> None:
        self._pruner = ToolResultPruner(ctx.config)
        ctx.capabilities.provide("tool_result_pruner", self._pruner, priority=10)

    async def teardown(self) -> None:
        self._pruner = None


__all__ = ["MARKER", "Config", "Plugin", "ToolResultPruner"]

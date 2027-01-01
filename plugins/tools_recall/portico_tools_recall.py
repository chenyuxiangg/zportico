"""tools.recall：按句柄把压缩淘汰的原始工具结果取回来。

压缩会把冷素材的正文换成一行句柄（路径 + 行区间 + CRC + `call_id`）。句柄只是
地址，正文一直在 `messages` 表里；这个工具按 `call_id` 把原文取回，模型不需要
重跑一遍 `sed`/`grep`，也不需要读工作区（文件可能已经变了）。

不提供「按路径/区间取历史」的入口：那等于绕开压缩把整段会话读回来。要按路径
取当前内容，用 `read`。
"""

from __future__ import annotations

from typing import Any

from portico.kernel.tooling import ToolResult, ToolSpec
from portico.sdk import PluginBase

PLUGIN_ID = "tools.recall"

#: 默认回灌多少字符；调用方可以用 `max_chars` 提到上限。
DEFAULT_MAX_CHARS = 8000
MAX_MAX_CHARS = 20000

DESCRIPTION = (
    "取回被上下文压缩淘汰的原文。两种入口：①传 call_id（句柄行里的原调用 id，"
    "形如 call_xxx）取回那次工具结果；②传 seq_range（如 \"1234-1260\"）按消息序号"
    "取回一段历史原文，适合 facts 索引里只有 seq 的场景。如果只是想看文件当前内容，"
    "用 read；recall 返回的是当时的原文，文件可能已经变了。"
)


class RecallProvider:
    """`tool_provider` 能力的实现：一个 `recall` 工具。"""

    plugin_id = PLUGIN_ID

    def __init__(self, history: Any = None) -> None:
        self._history = history

    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="recall",
                description=DESCRIPTION,
                parameters={
                    "type": "object",
                    "properties": {
                        "call_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": "句柄行里的原调用 id（形如 call_...）；与 seq_range 二选一",
                        },
                        "seq_range": {
                            "type": "string",
                            "description": "消息序号区间，如 \"1234-1260\"（闭区间）；与 call_id 二选一",
                        },
                        "max_chars": {
                            "type": "integer",
                            "minimum": 200,
                            "maximum": MAX_MAX_CHARS,
                            "description": f"回灌的字符上限，默认 {DEFAULT_MAX_CHARS}",
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
                requires_approval=False,
                timeout_s=10.0,
                max_output_chars=MAX_MAX_CHARS,
                provider=PLUGIN_ID,
            )
        ]

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        if name != "recall":
            raise KeyError(f"未知 recall 工具：{name}")
        ctx = context or {}
        session_id = str(ctx.get("session_id") or "")
        if not session_id:
            raise ValueError("[no_session] recall 需要会话上下文才能查历史")
        service = self._service()
        if service is None:
            raise ValueError(
                "[unavailable] 当前部署没有会话历史能力（session_history），无法还原被淘汰的结果；"
                "请改用 read 读取路径，或重新执行原来的命令"
            )
        call_id = str(arguments.get("call_id") or "").strip()
        seq_range = str(arguments.get("seq_range") or "").strip()
        if bool(call_id) == bool(seq_range):
            raise ValueError("[invalid_arguments] call_id 与 seq_range 必须恰好传一个")
        try:
            limit = int(arguments.get("max_chars") or DEFAULT_MAX_CHARS)
        except (TypeError, ValueError):
            limit = DEFAULT_MAX_CHARS
        limit = max(200, min(limit, MAX_MAX_CHARS))
        if seq_range:
            return self._recall_range(service, session_id, seq_range, limit)
        found = service.tool_output(session_id, call_id)
        if not found:
            raise ValueError(
                f"[not_found] 找不到 call_id={call_id} 的原始结果；可能已被清理，"
                "或这个 id 不是工具调用的 call_id"
            )
        text = str(found.get("text") or "")
        truncated = len(text) > limit
        if truncated:
            text = (
                text[:limit]
                + f"\n\n[... 已截断：原文共 {len(text)} 字符，需要更多请提高 max_chars（上限 "
                f"{MAX_MAX_CHARS}），或改用 read 读文件区间]"
            )
        return ToolResult(
            value=text,
            meta={
                "recall": {
                    "call_id": call_id,
                    "chars": len(text),
                    "truncated": truncated,
                    "seq": found.get("seq"),
                }
            },
        )

    def _recall_range(
        self, service: Any, session_id: str, raw_range: str, limit: int
    ) -> ToolResult:
        import re

        match = re.fullmatch(r"\s*(\d+)\s*(?:[-~:]\s*(\d+))?\s*", raw_range)
        if not match:
            raise ValueError(
                "[invalid_arguments] seq_range 格式应为 start-end（如 1234-1260）"
            )
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if end < start:
            raise ValueError("[invalid_arguments] seq_range 的 end 不能小于 start")
        if end - start > 500:
            raise ValueError("[invalid_arguments] seq_range 一次最多取 500 条")
        entries = service.range_items(session_id, start - 1, end)
        if not entries:
            raise ValueError(
                f"[not_found] 找不到 seq {start}-{end} 的历史；可能已被清理或区间写错"
            )
        blocks: list[str] = []
        for entry in entries:
            seq = int((entry.get("vendor") or {}).get("portico.seq") or 0)
            item_type = entry.get("type") or "message"
            role = entry.get("role") or ""
            parts = [
                str(part.get("text") or "")
                for part in entry.get("content") or []
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            body = "".join(parts)
            if item_type == "function_call":
                body = f"[function_call {entry.get('name') or ''}] {entry.get('arguments')}"
            header = f"[seq {seq} · {item_type}{' · ' + role if role else ''}]"
            blocks.append(f"{header}\n{body}".strip())
        text = "\n\n".join(blocks)
        total = len(text)
        truncated = total > limit
        if truncated:
            text = text[:limit] + f"\n\n[... 已截断：本段共 {total} 字符]"
        return ToolResult(
            value=text,
            meta={
                "recall": {
                    "seq_range": f"{start}-{end}",
                    "chars": len(text),
                    "truncated": truncated,
                    "items": len(entries),
                }
            },
        )

    def _service(self) -> Any:
        if self._history is None:
            return None
        try:
            return self._history()
        except Exception:  # noqa: BLE001 - 能力查找失败按不可用处理
            return None


class Plugin(PluginBase):
    def __init__(self) -> None:
        self._provider: RecallProvider | None = None

    async def setup(self, ctx: Any) -> None:
        self._provider = RecallProvider(
            history=lambda: ctx.capabilities.get("session_history")
        )
        ctx.capabilities.provide("tool_provider", self._provider, priority=55)

    async def teardown(self) -> None:
        self._provider = None


__all__ = ["Plugin", "RecallProvider"]

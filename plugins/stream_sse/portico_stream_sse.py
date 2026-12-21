"""stream.sse：把语义事件编码成客户端协议的 SSE 帧。

帧格式：`id` / `event` / `data` 三行加空行；空闲时发 `: ping` 注释行心跳；
每个生成保留最近 N 条事件的环形缓冲，供断线后按 Last-Event-ID 回放。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict

from portico.sdk import PluginBase, StreamEvent

HEARTBEAT = b": ping\n\n"


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    buffer_size: int = 512
    heartbeat_s: float = 15.0
    replay_ttl_s: float = 300.0


@dataclass
class _Frame:
    id: int
    event: str
    data: dict[str, Any]

    def to_bytes(self) -> bytes:
        payload = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))
        return f"id: {self.id}\nevent: {self.event}\ndata: {payload}\n\n".encode()


@dataclass
class _Generation:
    frames: deque[_Frame] = field(default_factory=deque)
    last_id: int = 0
    finished: bool = False
    finished_at: float | None = None
    #: 有读者附着时才保留回放帧；掉线后只落盘，不再攒帧。
    buffering: bool = True


def client_frame(ev: StreamEvent, context: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """把内核语义事件映射成客户端事件名与载荷（见设计文档 §05 与附录 B）。"""
    base = {"request_id": ev.request_id} if ev.request_id else {}
    if ev.type == "start":
        fields = {
            "session_id": context.get("session_id"),
            "message_id": context.get("message_id"),
            "generation_id": context.get("generation_id"),
            "alias": context.get("alias"),
            "provider": ev.provider or context.get("provider"),
            "model": ev.model or context.get("model"),
        }
        return "session.started", {**base, **{k: v for k, v in fields.items() if v is not None}}
    if ev.type in ("text.delta", "text.done", "reasoning.delta", "reasoning.done"):
        return ev.type, {**base, "index": ev.index, "text": ev.text or ""}
    if ev.type == "tool_call.delta":
        return ev.type, {**base, "call_id": ev.call_id, "name": ev.name, "arguments": ev.text or ""}
    if ev.type == "tool_call.done":
        return ev.type, {
            **base,
            "call_id": ev.call_id,
            "name": ev.name,
            "arguments": ev.arguments or {},
            "requires_approval": bool((ev.raw or {}).get("requires_approval")),
        }
    if ev.type == "tool.start":
        return ev.type, {
            **base,
            "call_id": ev.call_id,
            "name": ev.name,
            "arguments": ev.arguments or {},
            "status": ev.status or "running",
        }
    if ev.type == "tool.approval_required":
        return ev.type, {
            **base,
            "call_id": ev.call_id,
            "name": ev.name,
            "arguments": ev.arguments or {},
            "status": ev.status or "pending",
            "reason": ev.message or "",
        }
    if ev.type == "tool.human_input_required":
        # 提问通道：问题正文与候选项放在 meta 里，界面渲染成可点选的卡片。
        meta = ev.meta or {}
        return ev.type, {
            **base,
            "call_id": ev.call_id,
            "name": ev.name,
            "arguments": ev.arguments or {},
            "status": ev.status or "pending",
            "reason": ev.message or "",
            "meta": {
                "input_id": str(meta.get("input_id") or ""),
                "question": str(meta.get("question") or ""),
                "options": list(meta.get("options") or []),
            },
        }
    if ev.type == "tool_result":
        return ev.type, {
            **base,
            "call_id": ev.call_id,
            "name": ev.name,
            "output": ev.output,
            "status": ev.status or "ok",
            "meta": ev.meta or {},
            # 失败时的结构化错误 `{ name, code, reason? }`：界面按 code 判别，
            # 不再解析错误文本（判据 11）。
            "error": ev.error or None,
        }
    if ev.type == "usage" and ev.usage is not None:
        usage = ev.usage
        return "usage", {
            **base,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            "cached_tokens": usage.cached_tokens,
            "cost_usd": usage.cost_usd,
            "cost_currency": usage.cost_currency,
        }
    if ev.type == "citation":
        return "citation", {**base, **(ev.citation or {})}
    if ev.type == "error":
        return "error", {
            **base,
            "code": ev.code or "internal_error",
            "message": ev.message or "",
            "retryable": bool(ev.retryable),
        }
    if ev.type == "end":
        return "done", {
            **base,
            "finish_reason": ev.finish_reason or "stop",
            "message_id": context.get("message_id"),
        }
    return ev.type, {
        **base,
        **ev.model_dump(exclude_none=True, exclude={"raw", "seq", "request_id", "type"}),
    }


class SSEEncoder:
    """`stream_encoder` 能力的默认实现。"""

    def __init__(self, config: Config) -> None:
        self._cfg = config
        self._generations: dict[str, _Generation] = {}

    # ---------- 编码 ----------

    def encode(
        self,
        events: AsyncIterator[StreamEvent],
        *,
        generation_id: str,
        context: dict[str, Any] | None = None,
    ) -> AsyncIterator[bytes]:
        return self._encode(events, generation_id, context or {})

    async def _encode(
        self,
        events: AsyncIterator[StreamEvent],
        generation_id: str,
        context: dict[str, Any],
    ) -> AsyncIterator[bytes]:
        gen = self._generations.setdefault(generation_id, _Generation())
        gen.finished, gen.finished_at = False, None
        gen.buffering = True
        iterator = events.__aiter__()
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=1)  # 背压：最多缓冲一条

        async def pump() -> None:
            try:
                async for ev in iterator:
                    await queue.put(("event", ev))
                await queue.put(("eof", None))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                await queue.put(("error", exc))

        task = asyncio.create_task(pump())
        try:
            while True:
                try:
                    kind, payload = await asyncio.wait_for(
                        queue.get(), timeout=self._cfg.heartbeat_s
                    )
                except TimeoutError:
                    yield HEARTBEAT
                    continue
                if kind == "eof":
                    break
                if kind == "error":
                    raise payload
                name, data = client_frame(payload, context)
                gen.last_id = payload.seq if payload.seq > gen.last_id else gen.last_id + 1
                frame = _Frame(gen.last_id, name, data)
                if gen.buffering:
                    gen.frames.append(frame)
                    while len(gen.frames) > self._cfg.buffer_size:
                        gen.frames.popleft()
                yield frame.to_bytes()
        finally:
            gen.finished, gen.finished_at = True, time.monotonic()
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(RuntimeError):
                    await aclose()
            self._prune()

    # ---------- 回放 ----------

    def replay(self, generation_id: str, last_event_id: int) -> list[bytes] | None:
        """返回该生成中 id 大于 last_event_id 的帧；缓冲已过期或生成未知时返回 None。"""
        self._prune()
        gen = self._generations.get(generation_id)
        if gen is None or not gen.frames:
            return None
        if last_event_id + 1 < gen.frames[0].id:
            return None
        return [frame.to_bytes() for frame in gen.frames if frame.id > last_event_id]

    def set_buffering(self, generation_id: str, enabled: bool) -> None:
        """掉线后关掉回放缓冲（只落盘）；重新附着时再打开。

        打开时从当前时刻重新攒帧，掉线期间的空洞由会话同步流按轮重放补齐。
        """
        gen = self._generations.get(generation_id)
        if gen is None:
            return
        gen.buffering = enabled
        if not enabled:
            gen.frames.clear()

    def discard(self, generation_id: str) -> None:
        self._generations.pop(generation_id, None)

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [
            gid
            for gid, gen in self._generations.items()
            if gen.finished
            and gen.finished_at is not None
            and now - gen.finished_at > self._cfg.replay_ttl_s
        ]
        for gid in expired:
            del self._generations[gid]


class Plugin(PluginBase):
    config_model = Config

    async def setup(self, ctx: Any) -> None:
        self.encoder = SSEEncoder(ctx.config)
        ctx.capabilities.provide("stream_encoder", self.encoder)

    async def teardown(self) -> None:
        self.encoder = None  # type: ignore[assignment]

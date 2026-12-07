"""E2E 用的假模型适配器：把用户输入回显，并给出可预测的 usage。

不依赖任何厂商密钥，用来验证"内核 + 插件 + 客户端"的整条链路。
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from portico.sdk import (
    CanonicalRequest,
    CanonicalResponse,
    ContentPart,
    Item,
    ModelCaps,
    PluginBase,
    StreamEvent,
    Usage,
)


class Plugin(PluginBase):
    name = "fake"

    async def setup(self, ctx: Any) -> None:
        self.delay = float(ctx.config.get("delay", 0.0))
        self.cancelled = 0
        self.requests: list[CanonicalRequest] = []
        ctx.capabilities.provide("llm_provider", self)

    async def caps(self, model: str) -> ModelCaps:
        return ModelCaps(
            context_window=128000,
            max_output_tokens=4096,
            streaming=True,
            tools=True,
            vision=True,
            reasoning=True,
            json_schema=True,
            prompt_caching=True,
        )

    async def complete(self, req: CanonicalRequest) -> CanonicalResponse:
        self.requests.append(req)
        text = f"echo: {req.last_user_text()}"
        return CanonicalResponse(
            request_id=req.id,
            items=[Item(type="message", role="assistant", content=[ContentPart(type="text", text=text)])],
            usage=Usage(input_tokens=len(req.last_user_text()), output_tokens=len(text)),
            finish_reason="stop",
        )

    async def stream(self, req: CanonicalRequest) -> AsyncIterator[StreamEvent]:
        self.requests.append(req)
        text = f"echo: {req.last_user_text()}"
        deployment = req.deployment
        try:
            yield StreamEvent(
                type="start",
                model=deployment.model if deployment else req.model,
                provider=deployment.provider if deployment else "fake",
            )
            for ch in text:
                if self.delay:
                    await asyncio.sleep(self.delay)
                yield StreamEvent(type="text.delta", index=0, text=ch)
            yield StreamEvent(
                type="usage",
                usage=Usage(input_tokens=len(req.last_user_text()), output_tokens=len(text)),
            )
            yield StreamEvent(type="end", finish_reason="stop")
        finally:
            self.cancelled += 1  # 生成器被关闭即视为上游被取消

    async def embed(self, texts: list[str], model: str) -> list[list[float]]:
        return [[float(len(t)), 0.0, 1.0] for t in texts]

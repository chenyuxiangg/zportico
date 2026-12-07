"""能力接口协议：插件之间只通过这些接口互相发现。"""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Protocol

from ..kernel.types import CanonicalRequest, CanonicalResponse, Deployment, ModelCaps, StreamEvent


class LLMProvider(Protocol):
    name: str

    async def caps(self, model: str) -> ModelCaps: ...

    async def complete(self, req: CanonicalRequest) -> CanonicalResponse: ...

    def stream(self, req: CanonicalRequest) -> AsyncIterator[StreamEvent]: ...

    async def embed(self, texts: list[str], model: str) -> list[list[float]]: ...


class Router(Protocol):
    def route(self, req: CanonicalRequest, candidates: list[Deployment]) -> Deployment | None: ...


class Meter(Protocol):
    async def record(self, usage: Any) -> None: ...

    async def query(self, **filters: Any) -> list[dict[str, Any]]: ...


class StreamEncoder(Protocol):
    def encode(
        self,
        events: AsyncIterator[StreamEvent],
        *,
        generation_id: str,
        last_event_id: int | None = None,
    ) -> AsyncIterator[bytes]: ...


class Endpoint(Protocol):
    def routes(self) -> list[tuple[str, Any]]: ...

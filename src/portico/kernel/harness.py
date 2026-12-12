"""PluginHarness：插件契约测试夹具。

在临时数据目录里起一个内核，自带假的 `llm_provider` 与内存存储，
插件可以脱离真实厂商做契约测试。
"""
from __future__ import annotations

import asyncio
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from .config import KernelConfig, PluginConfig
from .kernel import Kernel
from .plugins import PluginRecord, load_manifest
from .types import (
    CanonicalRequest,
    CanonicalResponse,
    ContentPart,
    Deployment,
    Item,
    ModelCaps,
    StreamEvent,
    Usage,
)


class FakeLLMProvider:
    """可编程的假适配器：脚本化事件、注入错误、记录请求与取消。"""

    name = "fake"

    def __init__(self) -> None:
        self.requests: list[CanonicalRequest] = []
        self.script: list[StreamEvent] = [
            StreamEvent(type="start", model="fake-model", provider="fake"),
            StreamEvent(type="text.delta", index=0, text="你好"),
            StreamEvent(type="usage", usage=Usage(input_tokens=10, output_tokens=2)),
            StreamEvent(type="end", finish_reason="stop"),
        ]
        self.error: Exception | None = None
        self.delay: float = 0.0
        self.complete_text: str = "你好"
        self.closed = False
        self.caps_map: dict[str, ModelCaps] = {}

    async def caps(self, model: str) -> ModelCaps:
        return self.caps_map.get(model, ModelCaps(streaming=True, tools=True, vision=True, reasoning=True))

    async def complete(self, req: CanonicalRequest) -> CanonicalResponse:
        self.requests.append(req)
        if self.error is not None:
            raise self.error
        return CanonicalResponse(
            request_id=req.id,
            items=[
                Item(
                    type="message",
                    role="assistant",
                    content=[ContentPart(type="text", text=self.complete_text)],
                )
            ],
            usage=Usage(input_tokens=10, output_tokens=2),
            finish_reason="stop",
        )

    async def stream(self, req: CanonicalRequest) -> AsyncIterator[StreamEvent]:
        self.requests.append(req)
        if self.error is not None:
            raise self.error
        try:
            for ev in self.script:
                if self.delay:
                    await asyncio.sleep(self.delay)
                yield ev.model_copy(deep=True)
        finally:
            self.closed = True  # 生成器被关闭即视为上游被取消

    async def embed(self, texts: list[str], model: str) -> list[list[float]]:
        return [[float(len(t)), 0.0, 1.0] for t in texts]


class MemoryMeter:
    def __init__(self) -> None:
        self.records: list[Any] = []

    async def record(self, usage: Any) -> None:
        self.records.append(usage)

    async def query(self, **filters: Any) -> list[dict[str, Any]]:
        return [r if isinstance(r, dict) else r.model_dump() for r in self.records]


class FirstRouter:
    def route(self, req: CanonicalRequest, candidates: list[Deployment]) -> Deployment | None:
        return candidates[0] if candidates else None


class InMemoryStore:
    def __init__(self) -> None:
        self.items: dict[str, Any] = {}

    async def add(self, key: str, value: Any) -> None:
        self.items[key] = value

    async def upsert(self, key: str, value: Any) -> None:
        self.items[key] = value

    async def delete(self, key: str) -> None:
        self.items.pop(key, None)

    async def search(self, *args: Any, **kwargs: Any) -> list[Any]:
        return list(self.items.values())

    async def list(self, *args: Any, **kwargs: Any) -> list[Any]:
        return list(self.items.values())


class PluginHarness:
    def __init__(
        self,
        *,
        root: Path | None = None,
        data_dir: Path | None = None,
        plugins: dict[str, dict[str, Any]] | None = None,
        capabilities: dict[str, str] | None = None,
        concurrency: int = 4,
        config_overrides: dict[str, Any] | None = None,
    ) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="portico-harness-") if root is None else None
        base = Path(root) if root is not None else Path(self._tmp.name)  # type: ignore[union-attr]
        self.root = base
        config = KernelConfig(
            root=base,
            data_dir=data_dir or (base / "data"),
            plugins=plugins or {},
            capabilities=capabilities or {},
            concurrency=concurrency,
            log_level="WARNING",
            **(config_overrides or {}),
        )
        self.kernel = Kernel(config)
        self.fake_llm = FakeLLMProvider()
        self.meter = MemoryMeter()
        self.router = FirstRouter()
        self.store = InMemoryStore()

    def provide(self, name: str, impl: Any, *, plugin_id: str = "harness.extra", priority: int = 1000) -> None:
        self.kernel.capabilities.provide(name, plugin_id, impl, priority=priority)

    def register_fakes(self) -> None:
        self.provide("llm_provider", self.fake_llm, plugin_id="harness.fake_llm")
        self.provide("meter", self.meter, plugin_id="harness.meter")
        self.provide("router", self.router, plugin_id="harness.router")
        self.provide("memory_store", self.store, plugin_id="harness.store")
        self.provide("vector_store", self.store, plugin_id="harness.store")
        self.provide("embedder", self.fake_llm, plugin_id="harness.fake_llm")

    async def start(self) -> None:
        self.register_fakes()
        await self.kernel.startup()

    async def stop(self) -> None:
        await self.kernel.shutdown()
        if self._tmp is not None:
            self._tmp.cleanup()

    async def __aenter__(self) -> PluginHarness:
        await self.start()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.stop()

    async def load(self, plugin_dir: str | Path, *, config: dict[str, Any] | None = None) -> PluginRecord:
        directory = Path(plugin_dir)
        manifest = load_manifest(directory / "plugin.toml")
        if config is not None:
            self.kernel.config.plugins[manifest.id] = PluginConfig(config=config)
        self.kernel.plugins.add(manifest, directory)
        return await self.kernel.plugins.start(manifest.id)

    async def unload(self, plugin_id: str) -> PluginRecord:
        return await self.kernel.plugins.stop(plugin_id)

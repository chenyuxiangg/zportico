"""内核侧的插件上下文实现。"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .capabilities import CapabilityBinding, CapabilityRegistry
from .events import EventBus, Subscription
from .fs import ScopedFS
from .secrets import ScopedSecrets
from .storage import StorageFactory


class ScopedCapabilities:
    """插件视角的能力注册表：`provide` 会记到插件名下，停用时统一回收。"""

    def __init__(self, registry: CapabilityRegistry, plugin_id: str, provided: dict[str, Any]) -> None:
        self._registry = registry
        self._plugin_id = plugin_id
        self._provided = provided

    def provide(self, name: str, impl: Any, *, priority: int = 0) -> None:
        self._registry.provide(name, self._plugin_id, impl, priority=priority)
        self._provided[name] = impl

    def get(self, name: str, default: Any = None) -> Any:
        return self._registry.get(name, default)

    def require(self, name: str) -> Any:
        return self._registry.require(name)

    def get_from(self, plugin_id: str, name: str, default: Any = None) -> Any:
        return self._registry.get_from(plugin_id, name, default)

    def providers(self, name: str) -> list[CapabilityBinding]:
        return self._registry.providers(name)

    def missing(self, names: list[str]) -> list[str]:
        return [n for n in names if self._registry.get(n) is None]


class ScopedEvents:
    """插件视角的事件总线：订阅自动记到插件名下，停用时统一取消。"""

    def __init__(self, bus: EventBus, plugin_id: str) -> None:
        self._bus = bus
        self._plugin_id = plugin_id

    def subscribe(self, pattern: str, handler: Any) -> Subscription:
        return self._bus.subscribe(pattern, handler, plugin_id=self._plugin_id)

    def unsubscribe(self, sub: Subscription) -> None:
        self._bus.unsubscribe(sub)

    async def publish(self, name: str, payload: dict[str, Any] | None = None) -> None:
        await self._bus.publish(name, payload)


@dataclass
class PluginContext:
    plugin_id: str
    config: Any
    capabilities: ScopedCapabilities
    events: ScopedEvents
    http: httpx.AsyncClient
    fs: ScopedFS
    storage: StorageFactory
    secrets: ScopedSecrets
    logger: logging.Logger
    data_dir: Path
    runtime: Any  # Kernel：内核服务句柄（请求管线、插件管理、端点挂载）
    system_prompt: Any = None  # SystemPromptRegistry（插件可注册 section）


__all__ = ["PluginContext", "ScopedCapabilities", "ScopedEvents"]

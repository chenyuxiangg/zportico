"""能力注册表：面向接口，而不是面向实现。

插件之间只通过能力名互相发现；`capabilities:` 配置决定每个能力绑定到哪个实现，
缺省取优先级最高的已启用插件。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .errors import CapabilityNotFound


@dataclass
class CapabilityBinding:
    name: str
    plugin_id: str
    impl: Any
    priority: int = 0


class CapabilityRegistry:
    def __init__(self, bindings: dict[str, str] | None = None, *, logger: logging.Logger | None = None) -> None:
        self._bindings = dict(bindings or {})
        self._items: dict[str, list[CapabilityBinding]] = {}
        self._logger = logger or logging.getLogger("portico")

    def provide(self, name: str, plugin_id: str, impl: Any, *, priority: int = 0) -> None:
        self._items.setdefault(name, [])
        self._items[name] = [b for b in self._items[name] if b.plugin_id != plugin_id]
        self._items[name].append(CapabilityBinding(name, plugin_id, impl, priority))
        self._items[name].sort(key=lambda b: (-b.priority, b.plugin_id))

    def revoke_plugin(self, plugin_id: str) -> None:
        for name in list(self._items):
            self._items[name] = [b for b in self._items[name] if b.plugin_id != plugin_id]
            if not self._items[name]:
                del self._items[name]

    def providers(self, name: str) -> list[CapabilityBinding]:
        return list(self._items.get(name, []))

    def get(self, name: str, default: Any = None) -> Any:
        binding = self._resolve(name)
        return binding.impl if binding is not None else default

    def require(self, name: str) -> Any:
        binding = self._resolve(name)
        if binding is None:
            raise CapabilityNotFound(f"没有可用的能力实现：{name}")
        return binding.impl

    def get_from(self, plugin_id: str, name: str, default: Any = None) -> Any:
        for binding in self._items.get(name, []):
            if binding.plugin_id == plugin_id:
                return binding.impl
        return default

    def _resolve(self, name: str) -> CapabilityBinding | None:
        items = self._items.get(name, [])
        if not items:
            return None
        bound_to = self._bindings.get(name)
        if bound_to:
            for binding in items:
                if binding.plugin_id == bound_to:
                    return binding
            self._logger.warning("能力 %s 绑定到插件 %s，但该插件当前未提供该能力", name, bound_to)
            return None
        return items[0]

    def names(self) -> list[str]:
        return sorted(self._items)

    def snapshot(self) -> dict[str, list[str]]:
        return {name: [b.plugin_id for b in items] for name, items in sorted(self._items.items())}

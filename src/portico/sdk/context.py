"""插件上下文协议（内核提供实现）。"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import BaseModel


class CapabilityRegistryView(Protocol):
    def get(self, name: str, default: Any = None) -> Any: ...

    def require(self, name: str) -> Any: ...

    def provide(self, name: str, impl: Any, *, priority: int = 0) -> None: ...


class EventBusView(Protocol):
    def subscribe(self, pattern: str, handler: Any, *, plugin_id: str | None = None) -> Any: ...

    async def publish(self, name: str, payload: dict[str, Any] | None = None) -> None: ...


class PluginContext(Protocol):
    plugin_id: str
    config: BaseModel | dict[str, Any]  # 已按插件自己的 schema 校验
    capabilities: CapabilityRegistryView  # 按能力取引用，不暴露实现
    events: EventBusView  # 发布与订阅事件
    http: httpx.AsyncClient  # 带追踪与出网白名单的 HTTP 客户端
    fs: Any  # ScopedFS：只能访问清单声明的目录
    storage: Any  # StorageFactory：sqlite / vectors / duckdb 连接工厂
    secrets: Any  # ScopedSecrets：只能读取清单声明的密钥名
    logger: logging.Logger
    data_dir: Path
    runtime: Any  # 内核服务句柄：请求管线、插件管理、端点挂载
    system_prompt: Any  # SystemPromptRegistry：插件可注册自己的提示词 section

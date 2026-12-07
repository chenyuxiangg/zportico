"""Portico 微内核。"""
from __future__ import annotations

from .app import create_app
from .capabilities import CapabilityRegistry
from .config import KernelConfig, load_config
from .errors import GatewayError
from .events import EventBus
from .hooks import DROP, HOOK_METAS, HookPipeline
from .kernel import Kernel
from .plugins import PluginManager, PluginManifest, PluginRecord, PluginState, load_manifest
from .types import (
    CanonicalRequest,
    CanonicalResponse,
    ContentPart,
    Deployment,
    Item,
    ModelCaps,
    RequestContext,
    SamplingParams,
    StreamEvent,
    SystemBlock,
    ToolDef,
    Usage,
    UsageRecord,
)

__all__ = [
    "DROP",
    "HOOK_METAS",
    "CanonicalRequest",
    "CanonicalResponse",
    "CapabilityRegistry",
    "ContentPart",
    "Deployment",
    "EventBus",
    "GatewayError",
    "HookPipeline",
    "Item",
    "Kernel",
    "KernelConfig",
    "ModelCaps",
    "PluginManager",
    "PluginManifest",
    "PluginRecord",
    "PluginState",
    "RequestContext",
    "SamplingParams",
    "StreamEvent",
    "SystemBlock",
    "ToolDef",
    "Usage",
    "UsageRecord",
    "create_app",
    "load_config",
    "load_manifest",
]

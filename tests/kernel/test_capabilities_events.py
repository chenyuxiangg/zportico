from __future__ import annotations

import pytest
from helpers import write_plugin

from portico.kernel.capabilities import CapabilityRegistry
from portico.kernel.errors import CapabilityNotFound
from portico.kernel.events import EventBus

PROVIDE_CODE = """
from portico.sdk import PluginBase


class Plugin(PluginBase):
    async def setup(self, ctx):
        self.pid = ctx.plugin_id
        ctx.capabilities.provide("thing", self, priority=PRIORITY)
"""


def test_registry_prefers_highest_priority_then_binding():
    registry = CapabilityRegistry()
    low, high = object(), object()
    registry.provide("thing", "a.low", low, priority=0)
    registry.provide("thing", "b.high", high, priority=10)
    assert registry.get("thing") is high

    bound = CapabilityRegistry({"thing": "a.low"})
    bound.provide("thing", "a.low", low, priority=0)
    bound.provide("thing", "b.high", high, priority=10)
    assert bound.get("thing") is low

    bound.revoke_plugin("a.low")
    assert bound.get("thing") is None
    with pytest.raises(CapabilityNotFound):
        bound.require("thing")


async def test_config_binding_selects_plugin(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.high", manifest='provides = ["thing"]', code=PROVIDE_CODE.replace("PRIORITY", "10"))
    write_plugin(plugins_dir, "demo.low", manifest='provides = ["thing"]', code=PROVIDE_CODE.replace("PRIORITY", "0"))
    h = make_harness(capabilities={"thing": "demo.low"})
    await h.start()
    assert h.kernel.capabilities.get("thing").pid == "demo.low"
    await h.stop()


async def test_event_bus_wildcard_and_error_isolation():
    bus = EventBus()
    seen: list[tuple[str, dict]] = []
    bus.subscribe("kb.*", lambda name, payload: seen.append((name, payload)))

    def boom(name, payload):
        raise RuntimeError("x")

    bus.subscribe("*", boom)
    await bus.publish("kb.indexed", {"id": 1})
    await bus.publish("other", {})
    assert seen == [("kb.indexed", {"id": 1})]

    sub = bus.subscribe("kb.*", lambda name, payload: seen.append((name, payload)))
    assert len(bus.subscribers("kb.indexed")) == 3
    bus.unsubscribe(sub)
    assert len(bus.subscribers("kb.indexed")) == 2
    await bus.publish("kb.indexed", {"id": 2})
    assert seen[-1] == ("kb.indexed", {"id": 2})


async def test_event_bus_handles_async_handlers():
    bus = EventBus()
    seen: list[str] = []

    async def handler(name, payload):
        seen.append(name)

    bus.subscribe("x", handler)
    await bus.publish("x")
    assert seen == ["x"]

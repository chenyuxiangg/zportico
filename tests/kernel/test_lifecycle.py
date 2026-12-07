from __future__ import annotations

import pytest
from helpers import write_plugin

from portico.kernel.errors import Conflict
from portico.kernel.plugins import PluginState

ORDER_CODE = """
from portico.sdk import PluginBase, hook


class Plugin(PluginBase):
    async def setup(self, ctx):
        self.ctx = ctx
        ctx.capabilities.provide("demo", self)

    @hook("on_startup")
    async def startup(self):
        await self.ctx.events.publish("test.started", {"id": self.ctx.plugin_id})
"""

FAIL_CODE = """
from portico.sdk import PluginBase


class Plugin(PluginBase):
    async def setup(self, ctx):
        ctx.capabilities.provide("broken", self)
        raise RuntimeError("boom")
"""

NEEDS_CODE = """
from portico.sdk import PluginBase


class Plugin(PluginBase):
    async def setup(self, ctx):
        self.store = ctx.capabilities.get("memory_store")
"""

PROVIDES_THING = """
from portico.sdk import PluginBase


class Plugin(PluginBase):
    async def setup(self, ctx):
        ctx.capabilities.provide("thing", self)
"""

TOGGLE_CODE = """
from portico.sdk import PluginBase, hook


class Plugin(PluginBase):
    async def setup(self, ctx):
        self.ctx = ctx
        ctx.capabilities.provide("demo", self)
        ctx.events.subscribe("ping", self.on_ping)

    async def on_ping(self, name, payload):
        await self.ctx.events.publish("pong", {"by": self.ctx.plugin_id})

    @hook("on_llm_pre")
    async def pre(self, req):
        return req.with_system_block("demo", "injected")

    async def teardown(self):
        await self.ctx.events.publish("test.teardown", {"id": self.ctx.plugin_id})
"""

CFG_CODE = """
from pydantic import BaseModel, ConfigDict

from portico.sdk import PluginBase


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    top_k: int = 3


class Plugin(PluginBase):
    config_model = Config

    async def setup(self, ctx):
        self.cfg = ctx.config
"""

EMPTY_CODE = "from portico.sdk import PluginBase\n\n\nclass Plugin(PluginBase):\n    pass\n"


async def test_start_order_follows_dependencies(make_harness, plugins_dir):
    hooks = "\n[hooks]\non_startup = {}"
    write_plugin(plugins_dir, "demo.a", manifest='depends = ["demo.b"]' + hooks, code=ORDER_CODE)
    write_plugin(plugins_dir, "demo.b", manifest=hooks, code=ORDER_CODE)
    h = make_harness()
    seen: list[str] = []
    h.kernel.events.subscribe("test.started", lambda name, payload: seen.append(payload["id"]))
    await h.start()
    assert seen == ["demo.b", "demo.a"]
    await h.stop()


async def test_failed_plugin_does_not_block_others(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.bad", manifest='provides = ["broken"]', code=FAIL_CODE)
    write_plugin(plugins_dir, "demo.good", manifest="\n[hooks]\non_startup = {}", code=ORDER_CODE)
    h = make_harness()
    await h.start()
    bad = h.kernel.plugins.get("demo.bad")
    assert bad.state is PluginState.FAILED
    assert "boom" in (bad.error or "")
    assert h.kernel.plugins.get("demo.good").state is PluginState.ACTIVE
    assert h.kernel.capabilities.get("broken") is None
    assert h.kernel.capabilities.get("demo") is not None
    await h.stop()


async def test_missing_capability_fails_plugin(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.needs", manifest='requires = ["nonexistent_cap"]', code=NEEDS_CODE)
    h = make_harness()
    await h.start()
    record = h.kernel.plugins.get("demo.needs")
    assert record.state is PluginState.FAILED
    assert "依赖未就绪" in (record.error or "")
    await h.stop()


async def test_declared_capability_must_be_registered(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.lazy", manifest='provides = ["lazy"]', code=EMPTY_CODE)
    h = make_harness()
    await h.start()
    record = h.kernel.plugins.get("demo.lazy")
    assert record.state is PluginState.FAILED
    assert "没有在 setup 中注册" in (record.error or "")
    await h.stop()


async def test_manifest_hooks_must_match_code(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.mismatch", manifest="\n[hooks]\non_llm_pre = {}", code=EMPTY_CODE)
    h = make_harness()
    await h.start()
    record = h.kernel.plugins.get("demo.mismatch")
    assert record.state is PluginState.FAILED
    assert "不一致" in (record.error or "")
    await h.stop()


async def test_disable_and_enable_without_restart(make_harness, plugins_dir):
    write_plugin(
        plugins_dir,
        "demo.toggle",
        manifest='provides = ["demo"]\n\n[hooks]\non_llm_pre = {}',
        code=TOGGLE_CODE,
    )
    h = make_harness()
    teardowns: list[str] = []
    h.kernel.events.subscribe("test.teardown", lambda name, payload: teardowns.append(payload["id"]))
    await h.start()
    kernel = h.kernel
    assert kernel.capabilities.get("demo") is not None
    assert [i.plugin_id for i in kernel.hooks.impls("on_llm_pre")] == ["demo.toggle"]
    assert kernel.events.subscribers("ping")

    info = await kernel.disable_plugin("demo.toggle")
    assert info["state"] == "disabled"
    assert teardowns == ["demo.toggle"]
    assert kernel.capabilities.get("demo") is None
    assert kernel.hooks.impls("on_llm_pre") == []
    assert kernel.events.subscribers("ping") == []

    info = await kernel.enable_plugin("demo.toggle")
    assert info["state"] == "active"
    assert kernel.capabilities.get("demo") is not None
    await h.stop()


async def test_disable_provider_requires_force(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.provider", manifest='provides = ["thing"]', code=PROVIDES_THING)
    write_plugin(plugins_dir, "demo.consumer", manifest='requires = ["thing"]', code=NEEDS_CODE)
    h = make_harness()
    await h.start()
    assert h.kernel.plugins.get("demo.consumer").state is PluginState.ACTIVE

    with pytest.raises(Conflict):
        await h.kernel.disable_plugin("demo.provider")

    await h.kernel.disable_plugin("demo.provider", force=True)
    assert h.kernel.plugins.get("demo.provider").state is PluginState.DISABLED
    assert h.kernel.plugins.get("demo.consumer").state is PluginState.DISABLED
    await h.stop()


async def test_plugin_config_is_validated(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.cfg", code=CFG_CODE)
    h = make_harness(plugins={"demo.cfg": {"config": {"top_k": 5}}})
    await h.start()
    assert h.kernel.plugins.get("demo.cfg").state is PluginState.ACTIVE
    await h.stop()

    h2 = make_harness(plugins={"demo.cfg": {"config": {"unknown": 1}}})
    await h2.start()
    record = h2.kernel.plugins.get("demo.cfg")
    assert record.state is PluginState.FAILED
    assert "配置非法" in (record.error or "")
    await h2.stop()


async def test_kernel_startup_is_idempotent(make_harness, plugins_dir):
    """重复调用 startup() 不应把已启动的插件打回 failed（曾导致钩子重复注册）。"""
    write_plugin(plugins_dir, "demo.idem", manifest='provides = ["thing"]', code=PROVIDES_THING)
    h = make_harness()
    await h.start()
    await h.kernel.startup()
    record = h.kernel.plugins.get("demo.idem")
    assert record.state is PluginState.ACTIVE
    assert h.kernel.capabilities.get("thing") is not None
    await h.stop()


async def test_disabled_in_config_is_not_started(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.off", manifest="\n[hooks]\non_startup = {}", code=ORDER_CODE)
    h = make_harness(plugins={"demo.off": {"enabled": False}})
    await h.start()
    assert h.kernel.plugins.get("demo.off").state is PluginState.DISABLED
    assert h.kernel.capabilities.get("demo") is None
    await h.stop()

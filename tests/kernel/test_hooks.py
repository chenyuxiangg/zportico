from __future__ import annotations

from helpers import collect, make_rc, make_request, write_plugin

from portico.kernel.errors import UpstreamError
from portico.kernel.plugins import PluginState

PRE_CODE = """
from portico.sdk import PluginBase, hook


class Plugin(PluginBase):
    async def setup(self, ctx):
        self.ctx = ctx

    @hook("on_llm_pre")
    async def pre(self, req):
        return req.with_system_block(self.ctx.plugin_id, "x", order=ORDER)
"""

DROP_CODE = """
from portico.sdk import DROP, PluginBase, hook


class Plugin(PluginBase):
    @hook("on_stream_event")
    async def filter(self, req, ev):
        if ev.type == "text.delta":
            return DROP
        return ev
"""

SLOW_CODE = """
import asyncio

from portico.sdk import PluginBase, hook


class Plugin(PluginBase):
    @hook("on_llm_pre")
    async def pre(self, req):
        await asyncio.sleep(1)
        return req.with_system_block("slow", "x")
"""

GATE_CODE = """
from portico.kernel.errors import AuthError
from portico.sdk import PluginBase, hook


class Plugin(PluginBase):
    @hook("on_request")
    async def gate(self, rc):
        raise AuthError("未登录")
"""

ROUTE_CODE = """
from portico.sdk import PluginBase, hook


class Plugin(PluginBase):
    @hook("on_route")
    async def route(self, req, candidates):
        return candidates[-1]
"""

BOOM_CODE = """
from portico.sdk import PluginBase, hook


class Plugin(PluginBase):
    @hook("on_llm_pre")
    async def pre(self, req):
        raise RuntimeError("boom")
"""


async def _start(make_harness, plugins_dir, specs, **kwargs):
    for spec in specs:
        write_plugin(plugins_dir, **spec)
    h = make_harness(**kwargs)
    await h.start()
    return h


async def test_hooks_run_in_priority_order(make_harness, plugins_dir):
    h = await _start(
        make_harness,
        plugins_dir,
        [
            {
                "plugin_id": "demo.second",
                "manifest": "\n[hooks]\non_llm_pre = { priority = 20 }",
                "code": PRE_CODE.replace("ORDER", "20"),
            },
            {
                "plugin_id": "demo.first",
                "manifest": "\n[hooks]\non_llm_pre = { priority = 10 }",
                "code": PRE_CODE.replace("ORDER", "10"),
            },
        ],
    )
    await collect(h.kernel.stream_chat(make_request(), make_rc()))
    assert [b.name for b in h.fake_llm.requests[0].system_blocks] == ["demo.first", "demo.second"]
    await h.stop()


async def test_stream_event_can_be_dropped(make_harness, plugins_dir):
    h = await _start(
        make_harness,
        plugins_dir,
        [{"plugin_id": "demo.drop", "manifest": "\n[hooks]\non_stream_event = {}", "code": DROP_CODE}],
    )
    events = await collect(h.kernel.stream_chat(make_request(), make_rc()))
    assert [e.type for e in events] == ["start", "usage", "end"]
    await h.stop()


async def test_slow_hook_times_out_and_request_continues(make_harness, plugins_dir):
    h = await _start(
        make_harness,
        plugins_dir,
        [{"plugin_id": "demo.slow", "manifest": "\n[hooks]\non_llm_pre = { timeout_ms = 30 }", "code": SLOW_CODE}],
    )
    events = await collect(h.kernel.stream_chat(make_request(), make_rc()))
    assert [e.type for e in events] == ["start", "text.delta", "usage", "end"]
    assert h.fake_llm.requests[0].system_blocks == []
    await h.stop()


async def test_fail_closed_gate_rejects_request(make_harness, plugins_dir):
    h = await _start(
        make_harness,
        plugins_dir,
        [{"plugin_id": "demo.gate", "manifest": '\n[hooks]\non_request = { fail = "closed" }', "code": GATE_CODE}],
    )
    events = await collect(h.kernel.stream_chat(make_request(), make_rc()))
    assert [e.type for e in events] == ["error", "end"]
    assert events[0].code == "unauthorized"
    assert h.fake_llm.requests == []
    await h.stop()


async def test_on_route_is_first_result(make_harness, plugins_dir):
    h = await _start(
        make_harness,
        plugins_dir,
        [{"plugin_id": "demo.route", "manifest": "\n[hooks]\non_route = {}", "code": ROUTE_CODE}],
    )
    await collect(h.kernel.stream_chat(make_request(), make_rc()))
    assert h.fake_llm.requests[0].deployment.model == "fake-model-2"
    await h.stop()


async def test_circuit_breaker_disables_plugin(make_harness, plugins_dir):
    h = await _start(
        make_harness,
        plugins_dir,
        [{"plugin_id": "demo.boom", "manifest": "\n[hooks]\non_llm_pre = {}", "code": BOOM_CODE}],
        config_overrides={"breaker_fail_threshold": 2},
    )
    errors: list[dict] = []
    h.kernel.events.subscribe("plugin.error", lambda name, payload: errors.append(payload))
    for _ in range(2):
        events = await collect(h.kernel.stream_chat(make_request(), make_rc()))
        assert [e.type for e in events] == ["start", "text.delta", "usage", "end"]
    assert h.kernel.plugins.get("demo.boom").state is PluginState.DISABLED
    assert any(e.get("phase") == "circuit_breaker" for e in errors)
    await h.stop()


async def test_fail_closed_plugin_is_never_tripped(make_harness, plugins_dir):
    h = await _start(
        make_harness,
        plugins_dir,
        [{"plugin_id": "demo.gate", "manifest": '\n[hooks]\non_request = { fail = "closed" }', "code": GATE_CODE}],
        config_overrides={"breaker_fail_threshold": 2},
    )
    for _ in range(3):
        await collect(h.kernel.stream_chat(make_request(), make_rc()))
    assert h.kernel.plugins.get("demo.gate").state is PluginState.ACTIVE
    await h.stop()


async def test_upstream_error_is_reported_as_error_event(make_harness, plugins_dir):
    h = await _start(make_harness, plugins_dir, [])
    h.fake_llm.error = UpstreamError("上游炸了")
    statuses: list[str] = []
    h.kernel.events.subscribe("request.finished", lambda name, payload: statuses.append(payload["status"]))
    events = await collect(h.kernel.stream_chat(make_request(), make_rc()))
    assert [e.type for e in events] == ["error", "end"]
    assert events[0].code == "upstream_error"
    assert events[0].retryable is True
    await h.kernel.drain()
    assert statuses == ["failed"]
    await h.stop()

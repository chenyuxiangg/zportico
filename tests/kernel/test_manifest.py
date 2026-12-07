from __future__ import annotations

import pytest
from helpers import write_plugin

from portico.kernel.errors import ManifestError
from portico.kernel.plugins import PluginState

OK_CODE = "from portico.sdk import PluginBase\n\n\nclass Plugin(PluginBase):\n    pass\n"


async def test_valid_manifest_is_accepted(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.ok", code=OK_CODE)
    h = make_harness()
    await h.start()
    assert h.kernel.plugins.get("demo.ok").state is PluginState.ACTIVE
    await h.stop()


@pytest.mark.parametrize(
    "kwargs,needle",
    [
        ({"api": "2"}, "不兼容"),
        ({"manifest": 'isolation = "subprocess"'}, "暂未支持"),
        ({"manifest": 'permissions = ["storage:mysql"]'}, "权限声明非法"),
        ({"manifest": 'permissions = ["network:egress"]'}, "egress"),
        ({"manifest": 'permissions = ["secrets:read"]'}, "secrets"),
        ({"manifest": "\n[hooks]\nnot_a_hook = {}"}, "未知钩子"),
    ],
)
async def test_invalid_manifest_marks_plugin_failed(make_harness, plugins_dir, kwargs, needle):
    write_plugin(plugins_dir, "demo.bad", code=OK_CODE, **kwargs)
    h = make_harness()
    await h.start()
    record = h.kernel.plugins.get("demo.bad")
    assert record.state is PluginState.FAILED
    assert record.invalid
    assert needle in (record.error or "")
    await h.stop()


async def test_malformed_entry_is_rejected(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.entry", code=OK_CODE, entry="no_colon_here")
    h = make_harness()
    await h.start()
    record = h.kernel.plugins.get("demo.entry")
    assert record.state is PluginState.FAILED
    assert "entry" in (record.error or "")
    await h.stop()


async def test_duplicate_plugin_id_is_rejected(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.dup", code=OK_CODE)
    write_plugin(plugins_dir, "demo.dup", code=OK_CODE, module="portico_test_dup2", dirname="demo_dup2")
    h = make_harness()
    with pytest.raises(ManifestError):
        await h.start()


async def test_dependency_cycle_is_rejected(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.a", manifest='depends = ["demo.b"]', code=OK_CODE)
    write_plugin(plugins_dir, "demo.b", manifest='depends = ["demo.a"]', code=OK_CODE)
    h = make_harness()
    await h.start()
    for pid in ("demo.a", "demo.b"):
        record = h.kernel.plugins.get(pid)
        assert record.state is PluginState.FAILED
        assert "环" in (record.error or "")
    await h.stop()


async def test_unknown_dependency_is_rejected(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.lonely", manifest='depends = ["demo.ghost"]', code=OK_CODE)
    h = make_harness()
    await h.start()
    record = h.kernel.plugins.get("demo.lonely")
    assert record.state is PluginState.FAILED
    assert "demo.ghost" in (record.error or "")
    await h.stop()

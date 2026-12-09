from __future__ import annotations

import pytest
from helpers import write_plugin

from portico.kernel.errors import ManifestError, PermissionDenied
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


FS_CODE = """
from portico.sdk import PluginBase


class Plugin(PluginBase):
    def __init__(self):
        self.fs = None

    async def setup(self, ctx):
        self.fs = ctx.fs
"""


async def test_fs_permission_path_is_parsed_from_the_manifest(make_harness, plugins_dir):
    """清单里的 `fs.read:<路径>` 要能落到 ScopedFS 的读根上。

    路径取的是第一个冒号之后的全部内容——绝对路径里还会再出现冒号，
    按固定段数切会直接 IndexError（现有插件都没声明 fs 权限，所以一直没暴露）。
    """
    write_plugin(
        plugins_dir,
        "demo.fs",
        manifest='permissions = ["fs.read:allowed", "fs.write:allowed"]',
        code=FS_CODE,
    )
    h = make_harness()
    await h.start()
    record = h.kernel.plugins.get("demo.fs")
    assert record.state is PluginState.ACTIVE, record.error
    fs = record.instance.fs
    fs.write_text("allowed/a.txt", "x")
    assert fs.read_text("allowed/a.txt") == "x"
    with pytest.raises(PermissionDenied):
        fs.read_text("elsewhere/a.txt")
    await h.stop()

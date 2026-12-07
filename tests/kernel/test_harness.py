from __future__ import annotations

from pathlib import Path

from helpers import write_plugin

from portico.kernel.harness import PluginHarness
from portico.kernel.plugins import PluginState

PROVIDER_CODE = """
from portico.sdk import PluginBase


class Plugin(PluginBase):
    async def setup(self, ctx):
        ctx.capabilities.provide("demo", self)
"""


async def test_harness_load_and_unload(tmp_path: Path):
    h = PluginHarness(root=tmp_path)
    await h.start()
    directory = write_plugin(tmp_path / "extra", "demo.harness", manifest='provides = ["demo"]', code=PROVIDER_CODE)
    record = await h.load(directory)
    assert record.state is PluginState.ACTIVE
    assert h.kernel.capabilities.get("demo") is not None

    await h.unload("demo.harness")
    assert h.kernel.capabilities.get("demo") is None
    await h.stop()


async def test_harness_provides_fakes(harness):
    assert harness.kernel.capabilities.get("llm_provider") is harness.fake_llm
    assert harness.kernel.capabilities.get("meter") is harness.meter
    assert await harness.fake_llm.embed(["abc"], "embed") == [[3.0, 0.0, 1.0]]

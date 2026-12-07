from __future__ import annotations

from pathlib import Path

import pytest
from helpers import MODELS_YAML

from portico.kernel.harness import PluginHarness


@pytest.fixture
def plugins_dir(tmp_path: Path) -> Path:
    path = tmp_path / "plugins"
    path.mkdir(exist_ok=True)
    return path


@pytest.fixture
def models_file(tmp_path: Path) -> Path:
    path = tmp_path / "models.yaml"
    path.write_text(MODELS_YAML, encoding="utf-8")
    return path


@pytest.fixture
def make_harness(tmp_path: Path, models_file: Path):
    def _make(**kwargs) -> PluginHarness:
        harness = PluginHarness(root=tmp_path, **kwargs)
        harness.kernel.config.models_file = models_file
        return harness

    return _make


@pytest.fixture
async def harness(make_harness):
    instance = make_harness()
    await instance.start()
    try:
        yield instance
    finally:
        await instance.stop()

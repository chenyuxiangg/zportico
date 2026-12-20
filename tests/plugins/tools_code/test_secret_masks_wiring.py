"""tools.code 插件的遮蔽接线。

插件必须把内核推导出来的遮蔽清单交给沙箱；必须遮蔽的路径不存在时，
不注册 bash 工具（fail-closed），而不是照常给一个没遮蔽的沙箱。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from plugins.tools_code.portico_tools_code import Config, Plugin
from portico.kernel.config import KernelConfig


class _Capabilities:
    def __init__(self) -> None:
        self.provided: dict[str, Any] = {}

    def provide(self, name: str, provider: Any, priority: int = 0) -> None:
        self.provided[name] = provider


class _Ctx:
    """插件 setup 需要的最小上下文。"""

    def __init__(self, plugin_cfg: Config, kernel: KernelConfig) -> None:
        self.config = plugin_cfg
        self.runtime = type("_Runtime", (), {"config": kernel})()
        self.logger = logging.getLogger("test.tools_code")
        self.capabilities = _Capabilities()
        self.data_dir = kernel.base_dir
        self.plugin_id = "tools.code"


async def _setup(tmp_path: Path, *, data_dir: Path, config_dir: Path) -> Plugin:
    kernel = KernelConfig(
        data_dir=data_dir,
        source_path=config_dir / "portico.yaml",
        agent={
            "allowed_roots": [str(tmp_path)],
            "bash_sandbox": "bwrap",
        },
    )
    plugin = Plugin()
    await plugin.setup(_Ctx(Config(), kernel))  # type: ignore[arg-type]
    return plugin


async def test_plugin_passes_masks_to_sandbox(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    data_dir.mkdir()
    config_dir.mkdir()
    plugin = await _setup(tmp_path, data_dir=data_dir, config_dir=config_dir)
    provider = plugin._provider  # noqa: SLF001
    assert provider is not None
    masks = provider._mask_paths  # noqa: SLF001
    assert str(data_dir.resolve()) in masks
    assert str(config_dir.resolve()) in masks


async def test_plugin_drops_bash_when_required_mask_missing(tmp_path: Path) -> None:
    """数据目录不存在 = 遮蔽保证不了：不提供 bash 工具。"""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    plugin = await _setup(tmp_path, data_dir=tmp_path / "missing-data", config_dir=config_dir)
    provider = plugin._provider  # noqa: SLF001
    assert provider is not None
    names = [spec.name for spec in provider.tools()]
    assert "bash" not in names
    assert "read" in names


async def test_plugin_keeps_bash_when_masks_exist(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    data_dir.mkdir()
    config_dir.mkdir()
    plugin = await _setup(tmp_path, data_dir=data_dir, config_dir=config_dir)
    provider = plugin._provider  # noqa: SLF001
    assert provider is not None
    names = [spec.name for spec in provider.tools()]
    assert "bash" in names


@pytest.mark.parametrize("missing", ["data", "config"])
async def test_plugin_drops_bash_for_each_missing_required_mask(
    tmp_path: Path, missing: str
) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    data_dir.mkdir()
    config_dir.mkdir()
    if missing == "data":
        data_dir.rmdir()
    else:
        config_dir.rmdir()
    plugin = await _setup(tmp_path, data_dir=data_dir, config_dir=config_dir)
    provider = plugin._provider  # noqa: SLF001
    assert provider is not None
    assert "bash" not in [spec.name for spec in provider.tools()]

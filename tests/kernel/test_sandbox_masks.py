"""沙箱遮蔽路径的推导规则。

遮蔽清单必须跟着运行期配置走：换部署形态（容器 → 宿主原生）后，data_dir 与配置
目录都换了位置，写死的 `/data`、`/app/config` 会让遮蔽静默失效。
"""

from __future__ import annotations

from pathlib import Path

from portico.kernel.config import KernelConfig, load_config
from portico.kernel.sandbox import secret_mask_paths


def _config(tmp_path: Path, *, data_dir: Path, config_dir: Path) -> KernelConfig:
    return KernelConfig(
        data_dir=data_dir,
        source_path=config_dir / "portico.yaml",
    )


def test_data_dir_and_config_dir_are_required(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    required, _optional = secret_mask_paths(
        _config(tmp_path, data_dir=data_dir, config_dir=config_dir)
    )
    assert data_dir.resolve() in required
    assert config_dir.resolve() in required


def test_ssh_is_optional(tmp_path: Path) -> None:
    """容器里通常没有 ~/.ssh：可选路径不存在就跳过，不能因此报沙箱不可用。"""
    _required, optional = secret_mask_paths(
        _config(tmp_path, data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    )
    assert Path("~/.ssh").expanduser() in optional


def test_named_secret_masks_are_required(tmp_path: Path) -> None:
    """部署方点名的路径按必须遮蔽处理：写错路径要报错，不能当作没遮。"""
    other = tmp_path / "other-instance-data"
    cfg = _config(tmp_path, data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    cfg = cfg.model_copy(update={"agent": cfg.agent.model_copy(update={"secret_masks": [str(other)]})})
    required, optional = secret_mask_paths(cfg)
    assert other.resolve() in required
    assert other.resolve() not in optional


def test_load_config_records_source_path(tmp_path: Path) -> None:
    """配置文件位置要留下来：沙箱靠它遮蔽配置目录。"""
    config_file = tmp_path / "portico.yaml"
    config_file.write_text("root: /tmp\n", encoding="utf-8")
    config = load_config(config_file)
    assert config.source_path == config_file.resolve()
    required, _optional = secret_mask_paths(config)
    assert config_file.parent.resolve() in required

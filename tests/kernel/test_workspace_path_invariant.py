"""工作区路径不变量：容器里的工作区路径必须与宿主一致。

会话与项目在 SQLite 里存的是绝对工作区路径，worktree 的 gitdir 登记同样存绝对
路径。这两处一旦在宿主与容器之间对不上，就会出现「宿主 git worktree list 把每个
worktree 判成 prunable」「agent 报出来的路径在宿主上 cd 不进去」「宿主修好的
worktree 容器里认不出」这类问题 —— 而且不会在测试里自己暴露，所以在这里钉死。

判据：
- compose 里工作区在容器里的目标路径固定是 /workspaces；
- 宿主侧路径可配置（PORTICO_WORKSPACES），线上指到同名绝对路径；
- 容器默认配置的 allowed_roots / default_workspace 与之一致。
"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.yml"
CONTAINER_CONFIG = ROOT / "deploy" / "portico.container.yaml"

CONTAINER_WORKSPACES = "/workspaces"


def _volumes() -> list[str]:
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    return [str(v) for v in compose["services"]["zportico"]["volumes"]]


def _split(entry: str) -> tuple[str, str]:
    source, _, target = entry.rpartition(":")
    return source, target


def test_workspaces_container_path_is_fixed():
    """工作区在容器里的目标路径固定 /workspaces：改它等于要迁库里的绝对路径。"""
    targets = [_split(v)[1] for v in _volumes()]
    assert CONTAINER_WORKSPACES in targets, f"容器里的工作区路径被改了：{targets}"


def test_workspaces_host_side_is_configurable():
    """宿主侧路径要能配成与容器同名的绝对路径（线上 PORTICO_WORKSPACES=/workspaces）。"""
    entries = [v for v in _volumes() if _split(v)[1] == CONTAINER_WORKSPACES]
    assert len(entries) == 1, f"工作区挂载点应恰好一个：{_volumes()}"
    source = _split(entries[0])[0]
    assert "PORTICO_WORKSPACES" in source, f"宿主侧路径要能配：{source}"


def test_workspaces_not_mounted_elsewhere():
    """同一个宿主目录不能再挂到别的容器路径：两套路径必然对不上。"""
    sources = [_split(v)[0] for v in _volumes() if _split(v)[1] == CONTAINER_WORKSPACES]
    for other in _volumes():
        source, target = _split(other)
        assert source not in sources or target == CONTAINER_WORKSPACES, (
            f"工作区宿主目录被挂到了第二个容器路径 {target}"
        )


def test_container_config_allowed_roots_match():
    """容器默认配置里的 allowed_roots / default_workspace 必须就是 /workspaces。"""
    config = yaml.safe_load(CONTAINER_CONFIG.read_text(encoding="utf-8"))
    agent = config["agent"]
    assert agent["allowed_roots"] == [CONTAINER_WORKSPACES]
    assert agent["default_workspace"] == CONTAINER_WORKSPACES

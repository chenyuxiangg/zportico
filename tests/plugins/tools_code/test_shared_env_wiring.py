"""tools.code 接线：共享环境根进可写根、PATH / 变量注入。"""

from __future__ import annotations

import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "tools_code"
sys.path.insert(0, str(PLUGIN_DIR))

from portico_tools_code import CodeTools, Config  # noqa: E402


class FakeEnv:
    mode = "shared"

    def __init__(self, root: Path) -> None:
        self.root = root

    def session_env(self, session_id: str):
        if session_id != "s1":
            return None
        return {
            "enabled": True,
            "mode": "shared",
            "root": str(self.root),
            "env": {"PIP_CACHE_DIR": str(self.root / "cache" / "pip")},
            "path_prepend": [str(self.root / "bin")],
        }


def test_workspace_fs_adds_env_root_and_env_overrides(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    env_root = tmp_path / "envs" / "p"
    env_root.mkdir(parents=True)
    tools = CodeTools(
        Config(),
        allow_bash=False,
        mask_paths=[],
        project_env=lambda: FakeEnv(env_root),
    )
    fs = tools._workspace_fs({"session_id": "s1"}, str(workspace))  # noqa: SLF001
    assert env_root.resolve() in [Path(item).resolve() for item in fs.extra_write_roots]

    overrides = tools._env_overrides("s1")  # noqa: SLF001
    assert overrides["PIP_CACHE_DIR"].endswith("cache/pip")
    assert overrides["PATH"].startswith(str(env_root / "bin"))
    assert tools._env_overrides("other") == {}  # noqa: SLF001


def test_read_only_mode_only_grants_read(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    env_root = tmp_path / "envs" / "p"
    env_root.mkdir(parents=True)

    class ReadOnly(FakeEnv):
        mode = "read-only"

        def session_env(self, session_id: str):
            data = super().session_env(session_id)
            data["mode"] = "read-only"
            return data

    tools = CodeTools(
        Config(), allow_bash=False, mask_paths=[], project_env=lambda: ReadOnly(env_root)
    )
    fs = tools._workspace_fs({"session_id": "s1"}, str(workspace))  # noqa: SLF001
    assert env_root.resolve() not in [Path(item).resolve() for item in fs.extra_write_roots]
    assert env_root.resolve() in [Path(item).resolve() for item in fs.extra_roots]

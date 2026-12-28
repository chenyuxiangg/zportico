"""project_env 能力：会话 attach / env_step 编排 / 审计事件。"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "api_v1"
sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_env import ProjectEnvCapability  # noqa: E402

MANIFEST = """
[[link]]
target = "vendor/sdk"
source = "deps/setup/current"

[[step]]
name = "setup"
run = "echo setup"
cwd = "{gen}"
smoke = "true"
"""


class FakeStore:
    def __init__(self, session: dict) -> None:
        self.session = session
        self.env: dict | None = None
        self.events: list[tuple[str, dict]] = []

    def get_session(self, session_id: str):
        return self.session if session_id == self.session["id"] else None

    def set_session_env(self, session_id: str, payload):
        assert session_id == self.session["id"]
        self.env = payload

    def session_env(self, session_id: str):
        return self.env

    def append_state_event(self, *, session_id: str, type: str, payload: dict):
        self.events.append((type, payload))


def _agent(tmp_path: Path):
    return SimpleNamespace(
        allowed_roots=[str(tmp_path)],
        env_mode="shared",
        env_root=str(tmp_path / "envs"),
        env_cache_root=str(tmp_path / "cache"),
        env_toolchain_root="",
        env_python_bin="",
        env_node_bin="",
        env_keep_generations=3,
        env_step_requires_approval=False,
    )


@pytest.fixture()
def setup(tmp_path: Path):
    repo = tmp_path / "repo"
    worktree = tmp_path / "wt"
    (repo / ".portico").mkdir(parents=True)
    (repo / ".portico" / "env.toml").write_text(MANIFEST, encoding="utf-8")
    worktree.mkdir()
    session = {
        "id": "sess_1",
        "project_id": "proj_1",
        "repo": str(repo),
        "workspace": str(worktree),
        "worktree_status": "active",
    }
    store = FakeStore(session)
    capability = ProjectEnvCapability(store, agent_config=lambda: _agent(tmp_path))
    return capability, store, repo, worktree


def _runner(code=0, output="ok"):
    def run(command, *, cwd, env, extra_write=None, network=None, timeout_s=900.0):
        return code, output

    return run


def test_attach_session_records_env_and_event(setup) -> None:
    capability, store, _repo, worktree = setup
    data = capability.attach_session("sess_1")
    assert data and data["enabled"] is True
    assert store.env == data
    assert store.events and store.events[0][0] == "env.attach"
    assert capability.session_env("sess_1")["root"] == data["root"]
    assert data["pending"] == ["setup"]
    assert not (worktree / "vendor" / "sdk").exists()


@pytest.mark.asyncio
async def test_build_step_repins_session_and_audits(setup) -> None:
    capability, store, _repo, worktree = setup
    assert capability.attach_session("sess_1")["pending"] == ["setup"]
    result = await capability.build_step("sess_1", "setup", _runner())
    assert result["ok"] is True
    assert result["generation"] == "g1"
    assert result["env"]["pending"] == []
    assert (worktree / "vendor" / "sdk").is_symlink()
    assert any(event[0] == "env.step" and event[1]["ok"] for event in store.events)


@pytest.mark.asyncio
async def test_failed_step_reports_error_and_keeps_env(setup) -> None:
    capability, store, _repo, _worktree = setup
    capability.attach_session("sess_1")
    result = await capability.build_step("sess_1", "setup", _runner(code=2, output="boom"))
    assert result["ok"] is False
    assert "2" in result["error"]
    assert capability.session_env("sess_1")["pending"] == ["setup"]


@pytest.mark.asyncio
async def test_build_step_skips_already_ready(setup) -> None:
    capability, _store, _repo, _worktree = setup
    capability.attach_session("sess_1")
    first = await capability.build_step("sess_1", "setup", _runner())
    assert first["ok"] is True
    again = await capability.build_step("sess_1", "setup", _runner())
    assert again.get("skipped") is True

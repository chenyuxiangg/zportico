"""env 插件：工具注册、env_status / env_step 的编排（不启动内核）。"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "env"
sys.path.insert(0, str(PLUGIN_DIR))

import portico_env  # noqa: E402


class FakeCaps:
    def __init__(self, env_capability) -> None:
        self._env = env_capability
        self.provided: dict[str, object] = {}

    def provide(self, name: str, impl, *, priority: int = 0) -> None:
        self.provided[name] = impl

    def get(self, name: str):
        return self._env if name == "project_env" else None


class FakeEnvCapability:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.built: list[tuple[str, bool]] = []

    def session_env(self, session_id: str):
        return {
            "enabled": True,
            "mode": "shared",
            "root": str(self.root),
            "steps": [{"name": "python:deps", "ready": bool(self.built)}],
            "toolchains": {"python": "3.13.18"},
        }

    def status(self, session_id: str):
        return {
            "enabled": True,
            "mode": "shared",
            "root": str(self.root),
            "toolchains": {"python": "3.13.18"},
            "steps": [{"name": "python:deps", "ready": bool(self.built)}],
            "issues": [],
            "warnings": [],
        }

    async def build_step(self, session_id: str, step: str, runner, *, force: bool = False):
        self.built.append((step, force))
        return {"ok": True, "step": step, "generation": "g1", "duration_ms": 1, "output": "ok"}


@pytest.fixture()
def plugin_ctx(tmp_path: Path):
    root = tmp_path / "envs" / "proj"
    root.mkdir(parents=True)
    capability = FakeEnvCapability(root)
    caps = FakeCaps(capability)
    config = SimpleNamespace(
        base_dir=tmp_path,
        source_path=None,
        agent=SimpleNamespace(
            secret_masks=[],
            sandbox_network=True,
            bash_sandbox="none",
            env_step_requires_approval=False,
        ),
    )
    ctx = SimpleNamespace(
        runtime=SimpleNamespace(config=config),
        capabilities=caps,
        config=portico_env.Config(),
        logger=None,
    )
    return portico_env.Plugin(), ctx, caps, capability


async def test_setup_registers_status_and_step_tools(plugin_ctx) -> None:
    plugin, ctx, caps, _ = plugin_ctx
    await plugin.setup(ctx)
    provider = caps.provided["tool_provider"]
    names = {spec.name for spec in provider.tools()}
    assert {"env_status", "env_step", "env_repair"} <= names


async def test_env_status_reports_ready_and_pending(plugin_ctx) -> None:
    plugin, ctx, caps, _ = plugin_ctx
    await plugin.setup(ctx)
    provider = caps.provided["tool_provider"]
    result = await provider.execute("env_status", {}, context={"session_id": "s1"})
    text = str(result.value)
    assert "/envs/proj" in text
    assert "python:deps: pending" in text


async def test_env_step_builds_pending_and_reports_generation(plugin_ctx) -> None:
    plugin, ctx, caps, capability = plugin_ctx
    await plugin.setup(ctx)
    provider = caps.provided["tool_provider"]
    result = await provider.execute("env_step", {}, context={"session_id": "s1"})
    assert capability.built == [("python:deps", False)]
    assert "✓ python:deps → g1" in str(result.value)

    # 第二次：没有 pending，不应再次构建。
    second = await provider.execute("env_step", {}, context={"session_id": "s1"})
    assert "已全部就绪" in str(second.value)
    assert len(capability.built) == 1

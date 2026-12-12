"""agent.state：todo_write 工具与会话状态。"""

from __future__ import annotations

from pathlib import Path

from portico.kernel.harness import PluginHarness
from portico.kernel.tooling import ToolCall

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOL_RUNTIME_DIR = REPO_ROOT / "plugins" / "tool_runtime"
STATE_DIR = REPO_ROOT / "plugins" / "agent_state"


async def test_todo_write_persists_and_renders(tmp_path: Path):
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(STATE_DIR)
        runtime = harness.kernel.capabilities.require("tool_runtime")
        call = ToolCall(
            call_id="c1",
            name="todo_write",
            arguments={
                "todos": [
                    {"id": "1", "content": "inspect prompt", "status": "completed"},
                    {"id": "2", "content": "add todo tool", "status": "in_progress"},
                ]
            },
        )
        result = await runtime.execute(call, session_id="s1", context={"session_id": "s1"})
        assert "inspect prompt" in result.output
        state = harness.kernel.capabilities.require("agent_state")
        rendered = state.render_todos("s1")
        assert "## Current todos" in rendered
        assert "[x] inspect prompt" in rendered
        assert "[~] add todo tool" in rendered
        assert state.render_todos("other") == ""
    finally:
        await harness.stop()


async def test_todo_write_rejects_duplicate_ids(tmp_path: Path):
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(STATE_DIR)
        runtime = harness.kernel.capabilities.require("tool_runtime")
        call = ToolCall(
            call_id="c2",
            name="todo_write",
            arguments={
                "todos": [
                    {"id": "dup", "content": "a", "status": "pending"},
                    {"id": "dup", "content": "b", "status": "pending"},
                ]
            },
        )
        result = await runtime.execute(call, session_id="s1", context={"session_id": "s1"})
        assert result.status == "error"
        assert "唯一" in result.output or "非法" in result.output
    finally:
        await harness.stop()


async def test_goal_crud_and_prompt_render(tmp_path: Path):
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(STATE_DIR)
        runtime = harness.kernel.capabilities.require("tool_runtime")
        state = harness.kernel.capabilities.require("agent_state")

        async def call(name, args):
            return await runtime.execute(
                ToolCall(call_id=name, name=name, arguments=args),
                session_id="s1",
                context={"session_id": "s1"},
            )

        created = await call("create_goal", {"objective": "ship todo+goal", "max_goal_rounds": 5})
        assert "ship todo+goal" in created.output
        assert "ship todo+goal" in state.render_goal("s1")
        await call("update_goal", {"action": "pause"})
        assert "paused" in state.render_goal("s1")
        await call("update_goal", {"action": "resume"})
        assert "active" in state.render_goal("s1")
        await call("update_goal", {"action": "complete"})
        assert "complete" in state.render_goal("s1")
    finally:
        await harness.stop()


async def test_goal_round_bump_stops_after_complete(tmp_path: Path):
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(STATE_DIR)
        state = harness.kernel.capabilities.require("agent_state")
        state._store.save_goal("s1", __import__("portico_agent_state").Goal(objective="x", max_rounds=2))
        assert state.bump_goal_round("s1").rounds_started == 1
        assert state.bump_goal_round("s1").rounds_started == 2
        state._store.save_goal("s1", state.get_goal("s1").model_copy(update={"phase": "complete"}))
        assert state.bump_goal_round("s1").rounds_started == 2
    finally:
        await harness.stop()

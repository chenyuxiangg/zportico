"""agent.state：todo_write 与 goal（对齐 DSH 的 goal service + goal 工具语义）。

goal 的关键约定：

- `create_goal` / `edit|pause|resume` 只能在用户直接发起的轮次里调用；
  `complete|blocked` 也可以在 goal round 里调用；
- 更新必须带 `id + revision`，陈旧视图会被拒绝；
- 模型自己报 blocked 需要同一理由连续 N 轮（默认 3），否则拒绝；
- 续行权限是进程本地的：create/resume 才 arm，pause/complete/blocked 即 disarm。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from portico.kernel.harness import PluginHarness
from portico.kernel.tooling import ToolCall

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOL_RUNTIME_DIR = REPO_ROOT / "plugins" / "tool_runtime"
STATE_DIR = REPO_ROOT / "plugins" / "agent_state"


async def _boot(tmp_path: Path):
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    await harness.load(TOOL_RUNTIME_DIR)
    await harness.load(STATE_DIR)
    return harness


def _payload(result) -> dict:
    return json.loads(result.output)


async def test_todo_write_persists_and_renders(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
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
    harness = await _boot(tmp_path)
    try:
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


async def test_todo_write_builds_and_renders_a_task_tree(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        runtime = harness.kernel.capabilities.require("tool_runtime")
        call = ToolCall(
            call_id="tree",
            name="todo_write",
            arguments={
                "todos": [
                    {"id": "phase4", "content": "阶段 4：收件箱", "status": "in_progress"},
                    {
                        "id": "4a",
                        "content": "列表与未读数",
                        "status": "completed",
                        "parent_id": "phase4",
                    },
                    {
                        "id": "4b",
                        "content": "批量操作",
                        "status": "pending",
                        "parent_id": "phase4",
                        "weight": 2,
                    },
                ]
            },
        )
        result = await runtime.execute(call, session_id="s1", context={"session_id": "s1"})
        assert result.status == "ok"
        state = harness.kernel.capabilities.require("agent_state")
        items = state.list_todos("s1")
        assert [item.id for item in items] == ["phase4", "4a", "4b"]
        assert items[1].parent_id == "phase4"
        assert items[2].weight == 2
        rendered = state.render_todos("s1")
        assert "## Current todos (1/3 completed)" in rendered
        assert "  - [x] 列表与未读数" in rendered
        assert "  - [ ] 批量操作" in rendered
    finally:
        await harness.stop()


async def test_todo_tree_rejects_missing_parent_and_cycles(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        runtime = harness.kernel.capabilities.require("tool_runtime")

        async def write(todos: list[dict]):
            return await runtime.execute(
                ToolCall(call_id="bad-tree", name="todo_write", arguments={"todos": todos}),
                session_id="s1",
                context={"session_id": "s1"},
            )

        missing = await write(
            [{"id": "a", "content": "child", "status": "pending", "parent_id": "missing"}]
        )
        assert missing.status == "error"
        assert "父任务" in missing.output

        cycle = await write(
            [
                {"id": "a", "content": "a", "status": "pending", "parent_id": "b"},
                {"id": "b", "content": "b", "status": "pending", "parent_id": "a"},
            ]
        )
        assert cycle.status == "error"
        assert "环" in cycle.output
    finally:
        await harness.stop()


async def test_goal_tools_lifecycle_and_prompt(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        runtime = harness.kernel.capabilities.require("tool_runtime")
        state = harness.kernel.capabilities.require("agent_state")

        async def call(name: str, args: dict, **ctx):
            return await runtime.execute(
                ToolCall(call_id=name, name=name, arguments=args),
                session_id="s1",
                context={"session_id": "s1", "human": True, "goal_round": False, **ctx},
            )

        created = await call("create_goal", {"objective": "ship todo+goal", "max_goal_rounds": 5})
        goal = _payload(created)["goal"]
        assert goal["objective"] == "ship todo+goal"
        assert goal["phase"] == "active"
        assert goal["rounds_started"] == 0
        assert goal["max_rounds"] == 5
        assert goal["continuation"] == "armed"
        assert goal["id"] and goal["revision"] == 1

        rendered = state.render_goal("s1")
        assert f"- id: {goal['id']}" in rendered
        assert "- revision: 1" in rendered
        assert "- continuation: armed" in rendered
        assert "- rounds: 0/5" in rendered

        paused = await call(
            "update_goal", {"goal_id": goal["id"], "revision": 1, "action": "pause"}
        )
        assert _payload(paused)["goal"]["phase"] == "paused"
        assert state.is_armed("s1") is False

        # paused goal 只能由人通过 /goal resume（API）恢复，模型工具无权 resume。
        rejected = await call(
            "update_goal", {"goal_id": goal["id"], "revision": 2, "action": "resume"}
        )
        assert rejected.status == "error"
        assert "/goal resume" in rejected.output
        resumed = state.resume_for_human("s1")
        assert resumed.phase == "active"
        assert state.is_armed("s1") is True

        edited = await call(
            "update_goal",
            {"goal_id": goal["id"], "revision": 3, "action": "edit", "max_goal_rounds": 7},
        )
        assert _payload(edited)["goal"]["max_rounds"] == 7

        completed = await call(
            "update_goal", {"goal_id": goal["id"], "revision": 4, "action": "complete"}
        )
        assert _payload(completed)["goal"]["phase"] == "complete"
        assert state.is_armed("s1") is False
    finally:
        await harness.stop()


async def test_goal_lifecycle_tools_require_human_turn(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        runtime = harness.kernel.capabilities.require("tool_runtime")

        async def call(name: str, args: dict, **ctx):
            return await runtime.execute(
                ToolCall(call_id=name, name=name, arguments=args),
                session_id="s1",
                context={"session_id": "s1", "human": False, "goal_round": True, **ctx},
            )

        created = await call("create_goal", {"objective": "x"})
        assert created.status == "error"
        assert "用户直接发起" in created.output

        state = harness.kernel.capabilities.require("agent_state")
        goal = state.create_goal("s1", objective="x", max_rounds=3)
        for action in ("edit", "pause", "resume"):
            rejected = await call(
                "update_goal",
                {"goal_id": goal.id, "revision": goal.revision, "action": action},
            )
            assert rejected.status == "error", action
            assert "用户直接发起" in rejected.output

        # complete 在 goal round 里是允许的
        completed = await call(
            "update_goal",
            {"goal_id": goal.id, "revision": goal.revision, "action": "complete"},
        )
        assert completed.status == "ok"
        assert state.get_goal("s1").phase == "complete"
    finally:
        await harness.stop()


async def test_goal_update_rejects_stale_revision(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        runtime = harness.kernel.capabilities.require("tool_runtime")
        state = harness.kernel.capabilities.require("agent_state")
        goal = state.create_goal("s1", objective="x", max_rounds=3)

        stale = await runtime.execute(
            ToolCall(
                call_id="c",
                name="update_goal",
                arguments={"goal_id": goal.id, "revision": 99, "action": "complete"},
            ),
            session_id="s1",
            context={"session_id": "s1", "human": True, "goal_round": False},
        )
        assert stale.status == "error"
        assert "revision" in stale.output
        assert state.get_goal("s1").phase == "active"
    finally:
        await harness.stop()


async def test_next_goal_round_requires_armed_and_has_a_limit(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        state = harness.kernel.capabilities.require("agent_state")
        goal = state.create_goal("s1", objective="x", max_rounds=2)

        first = state.next_goal_round("s1", finish_reason="stop")
        assert first is not None and first["action"] == "continue"
        assert first["round"] == 1
        assert "<goal_round>" in first["prompt"]
        assert "Round: 1/2" in first["prompt"]

        second = state.next_goal_round("s1", finish_reason="stop")
        assert second is not None and second["round"] == 2

        blocked = state.next_goal_round("s1", finish_reason="stop")
        assert blocked == {
            "action": "blocked",
            "code": "round-limit",
            "message": "Goal reached its configured limit of 2 rounds.",
        }
        goal = state.get_goal("s1")
        assert goal is not None and goal.phase == "blocked"
        assert goal.blocked_code == "round-limit"
        assert state.is_armed("s1") is False

        # 未授权的 goal 不续行
        other = state.create_goal("s2", objective="y", max_rounds=5)
        state.pause_for_human("s2")
        assert state.next_goal_round("s2", finish_reason="stop") is None
        assert other.rounds_started == 0
    finally:
        await harness.stop()


async def test_max_tokens_disarms_continuation(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        state = harness.kernel.capabilities.require("agent_state")
        goal = state.create_goal("s1", objective="x", max_rounds=5)
        assert state.next_goal_round("s1", finish_reason="length") is None
        assert state.is_armed("s1") is False
        assert state.get_goal("s1").phase == "active"
        assert goal.rounds_started == 0
    finally:
        await harness.stop()


async def test_model_blocker_needs_consecutive_rounds(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        runtime = harness.kernel.capabilities.require("tool_runtime")
        state = harness.kernel.capabilities.require("agent_state")
        goal = state.create_goal("s1", objective="x", max_rounds=5)

        async def block(revision: int):
            return await runtime.execute(
                ToolCall(
                    call_id="b",
                    name="update_goal",
                    arguments={
                        "goal_id": goal.id,
                        "revision": revision,
                        "action": "blocked",
                        "blocked_reason": "same failure",
                    },
                ),
                session_id="s1",
                context={"session_id": "s1", "human": False, "goal_round": True},
            )

        # 第 1 轮上报：拒绝（还不到 3 轮）
        state.next_goal_round("s1", finish_reason="stop")  # rounds_started=1, revision=2
        first = await block(2)
        assert first.status == "error"
        assert "连续 3 轮" in first.output

        # 第 2 轮：同一理由累计到 2，仍拒绝
        state.next_goal_round("s1", finish_reason="stop")  # rounds_started=2, revision=3
        second = await block(3)
        assert second.status == "error"

        # 第 3 轮：达到阈值，接受 blocked
        state.next_goal_round("s1", finish_reason="stop")  # rounds_started=3, revision=4
        third = await block(4)
        assert third.status == "ok"
        goal = state.get_goal("s1")
        assert goal is not None and goal.phase == "blocked"
        assert goal.blocked_code == "model-reported"
    finally:
        await harness.stop()


async def test_goal_defaults_to_no_fixed_round_limit(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        state = harness.kernel.capabilities.require("agent_state")
        goal = state.create_goal("s1", objective="长期任务")
        assert goal.max_rounds == 0

        payload = state.goal_view("s1")["goal"]
        assert payload["max_rounds"] == 0
        assert payload["max_rounds_label"] == "unlimited"
        assert "- rounds: 0/unlimited" in state.render_goal("s1")
    finally:
        await harness.stop()


async def test_unlimited_goal_continues_past_old_round_limits(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        state = harness.kernel.capabilities.require("agent_state")
        goal = state.create_goal("s1", objective="长期任务", max_rounds=0)
        assert goal.max_rounds == 0
        # 直接把轮次推到远超旧默认值（40/256），验证 0 不受固定上限约束。
        state._store.save_goal(
            "s1",
            goal.model_copy(
                update={"rounds_started": 10_000, "revision": goal.revision + 1}
            ),
        )
        state._armed.discard("s1")
        rearmed = state.rearm_active("s1")
        assert rearmed is not None and rearmed.rounds_started == 10_000

        decision = state.next_goal_round("s1", finish_reason="stop")
        assert decision is not None
        assert decision["action"] == "continue"
        assert decision["round"] == 10_001
        assert decision["max_rounds"] == 0
        assert "Round: 10001 (no fixed limit)" in decision["prompt"]

        current = state.get_goal("s1")
        assert current is not None
        assert current.phase == "active"
        assert current.blocked_code is None
        assert state.is_armed("s1") is True
    finally:
        await harness.stop()


async def test_unlimited_goal_resume_ignores_round_quota(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        state = harness.kernel.capabilities.require("agent_state")
        goal = state.create_goal("s1", objective="x", max_rounds=0)
        state._store.save_goal(
            "s1",
            goal.model_copy(
                update={
                    "phase": "blocked",
                    "blocked_code": "round-limit",
                    "blocked_reason": "旧上限",
                    "rounds_started": 9_999,
                    "revision": goal.revision + 1,
                }
            ),
        )
        resumed = state.resume_for_human("s1")
        assert resumed.phase == "active"
        assert state.is_armed("s1") is True

        # 工具里的 resume 也要放行（human 轮次），不能被 0 当成“额度用完”。
        other = state.create_goal("s2", objective="y", max_rounds=0)
        state._store.save_goal(
            "s2",
            other.model_copy(
                update={
                    "phase": "blocked",
                    "blocked_code": "round-limit",
                    "blocked_reason": "旧上限",
                    "rounds_started": 9_999,
                    "revision": other.revision + 1,
                }
            ),
        )
        updated = state.update_goal(
            "s2", goal_id=other.id, revision=2, action="resume", human=True
        )
        assert updated.phase == "active"
        assert state.is_armed("s2") is True
    finally:
        await harness.stop()


async def test_update_goal_edit_distinguishes_omitted_and_zero_max_rounds(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        state = harness.kernel.capabilities.require("agent_state")
        goal = state.create_goal("s1", objective="x", max_rounds=5)

        # 不传 max_goal_rounds：只改 objective，上限保持 5。
        edited = state.update_goal(
            "s1",
            goal_id=goal.id,
            revision=goal.revision,
            action="edit",
            objective="新目标",
            human=True,
        )
        assert edited.max_rounds == 5
        assert edited.objective == "新目标"

        # 显式传 0：取消固定上限。
        uncapped = state.update_goal(
            "s1",
            goal_id=goal.id,
            revision=edited.revision,
            action="edit",
            max_rounds=0,
            human=True,
        )
        assert uncapped.max_rounds == 0
        assert uncapped.objective == "新目标"

        # 负数拒绝，且不落库。
        with pytest.raises(ValueError, match="负数"):
            state.update_goal(
                "s1",
                goal_id=goal.id,
                revision=uncapped.revision,
                action="edit",
                max_rounds=-1,
                human=True,
            )
        current = state.get_goal("s1")
        assert current is not None and current.max_rounds == 0
    finally:
        await harness.stop()


async def test_create_goal_rejects_negative_max_rounds(tmp_path: Path):
    harness = await _boot(tmp_path)
    try:
        state = harness.kernel.capabilities.require("agent_state")
        with pytest.raises(ValueError, match="负数"):
            state.create_goal("s1", objective="x", max_rounds=-3)
        assert state.get_goal("s1") is None
    finally:
        await harness.stop()


async def test_record_decision_persists_and_renders(tmp_path: Path):
    """已定决策：持久化、带上文件、每轮渲染成一块，空内容拒绝。"""
    harness = await _boot(tmp_path)
    try:
        runtime = harness.kernel.capabilities.require("tool_runtime")
        call = ToolCall(
            call_id="d1",
            name="record_decision",
            arguments={
                "content": "tiers 按 input 长度选档，不用 min_input 字段",
                "files": ["src/price.py"],
            },
        )
        result = await runtime.execute(call, session_id="s1", context={"session_id": "s1"})
        assert result.status == "ok"
        payload = json.loads(result.output)
        assert payload["decision"]["content"].startswith("tiers")
        assert payload["count"] == 1

        state = harness.kernel.capabilities.require("agent_state")
        decisions = state.list_decisions("s1")
        assert len(decisions) == 1
        assert decisions[0].files == ["src/price.py"]
        rendered = state.render_decisions("s1")
        assert "已定决策" in rendered
        assert "tiers 按 input 长度选档" in rendered
        assert "src/price.py" in rendered

        empty = ToolCall(call_id="d2", name="record_decision", arguments={"content": "  "})
        assert (
            await runtime.execute(empty, session_id="s1", context={"session_id": "s1"})
        ).status == "error"
    finally:
        await harness.stop()


async def test_decisions_are_capped_and_render_keeps_latest(tmp_path: Path):
    """决策只留最近一批；渲染只给最后 6 条，避免自己变成需要被压的东西。"""
    harness = await _boot(tmp_path)
    try:
        state = harness.kernel.capabilities.require("agent_state")
        for index in range(25):
            state.add_decision("s1", content=f"决定 {index:02d}", files=[])
        kept = state.list_decisions("s1")
        assert len(kept) == 20
        assert kept[-1].content == "决定 24"
        rendered = state.render_decisions("s1")
        assert "决定 24" in rendered and "决定 18" not in rendered
    finally:
        await harness.stop()

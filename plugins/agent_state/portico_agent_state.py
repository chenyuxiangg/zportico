"""agent.state：会话级 todo/goal 工具与 prompt 状态。"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from portico.kernel.storage import migrate
from portico.kernel.tooling import ToolResult, ToolSpec
from portico.sdk import PluginBase

PLUGIN_ID = "agent.state"
TodoStatus = Literal["pending", "in_progress", "completed"]
GoalPhase = Literal["active", "paused", "complete", "blocked"]


class TodoItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    content: str
    status: TodoStatus = "pending"


class Goal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    objective: str
    phase: GoalPhase = "active"
    rounds_started: int = 0
    max_rounds: int | None = None
    blocked_reason: str | None = None


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    db_name: str = "agent_state.db"


class AgentStateStore:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def replace_todos(self, session_id: str, todos: list[TodoItem]) -> list[TodoItem]:
        with self._conn:
            self._conn.execute("DELETE FROM todos WHERE session_id = ?", (session_id,))
            for position, todo in enumerate(todos):
                self._conn.execute(
                    "INSERT INTO todos (session_id, position, id, content, status, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, datetime('now'))",
                    (session_id, position, todo.id, todo.content, todo.status),
                )
        return todos

    def list_todos(self, session_id: str) -> list[TodoItem]:
        rows = self._conn.execute(
            "SELECT id, content, status FROM todos WHERE session_id = ? ORDER BY position ASC",
            (session_id,),
        ).fetchall()
        return [TodoItem(id=row["id"], content=row["content"], status=row["status"]) for row in rows]

    def get_goal(self, session_id: str) -> Goal | None:
        row = self._conn.execute("SELECT * FROM goals WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            return None
        return Goal(
            objective=row["objective"],
            phase=row["phase"],
            rounds_started=int(row["rounds_started"]),
            max_rounds=row["max_rounds"],
            blocked_reason=row["blocked_reason"],
        )

    def save_goal(self, session_id: str, goal: Goal) -> Goal:
        now = datetime.now(UTC).isoformat()
        with self._conn:
            self._conn.execute(
                "INSERT INTO goals"
                " (session_id, objective, phase, rounds_started, max_rounds, blocked_reason, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id) DO UPDATE SET objective=excluded.objective,"
                " phase=excluded.phase, rounds_started=excluded.rounds_started,"
                " max_rounds=excluded.max_rounds, blocked_reason=excluded.blocked_reason,"
                " updated_at=excluded.updated_at",
                (
                    session_id,
                    goal.objective,
                    goal.phase,
                    goal.rounds_started,
                    goal.max_rounds,
                    goal.blocked_reason,
                    now,
                    now,
                ),
            )
        return goal


class AgentState:
    plugin_id = PLUGIN_ID

    def __init__(self, store: AgentStateStore) -> None:
        self._store = store

    def list_todos(self, session_id: str) -> list[TodoItem]:
        return self._store.list_todos(session_id)

    def get_goal(self, session_id: str) -> Goal | None:
        return self._store.get_goal(session_id)

    def bump_goal_round(self, session_id: str) -> Goal | None:
        goal = self._store.get_goal(session_id)
        if goal is None or goal.phase != "active":
            return goal
        goal = goal.model_copy(update={"rounds_started": goal.rounds_started + 1})
        self._store.save_goal(session_id, goal)
        return goal

    def render_todos(self, session_id: str) -> str:
        todos = self.list_todos(session_id)
        if not todos:
            return ""
        marks = {"pending": "[ ]", "in_progress": "[~]", "completed": "[x]"}
        return "\n".join(["## Current todos", *(f"- {marks[t.status]} {t.content}" for t in todos)])

    def render_goal(self, session_id: str) -> str:
        goal = self.get_goal(session_id)
        if goal is None:
            return ""
        lines = ["## Current goal", f"- objective: {goal.objective}", f"- phase: {goal.phase}"]
        if goal.max_rounds is not None:
            lines.append(f"- rounds: {goal.rounds_started}/{goal.max_rounds}")
        if goal.blocked_reason:
            lines.append(f"- blocked_reason: {goal.blocked_reason}")
        return "\n".join(lines)


class AgentStateProvider:
    plugin_id = PLUGIN_ID

    def __init__(self, store: AgentStateStore) -> None:
        self._store = store

    def tools(self) -> list[ToolSpec]:
        no_args = {"type": "object", "properties": {}, "additionalProperties": False}
        return [
            ToolSpec(
                name="todo_write",
                description=(
                    "Replace this session's todo list. Use for multi-step work; keep one item "
                    "in_progress at a time, and mark completed only after verification."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "todos": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "content": {"type": "string"},
                                    "status": {
                                        "type": "string",
                                        "enum": ["pending", "in_progress", "completed"],
                                    },
                                },
                                "required": ["id", "content", "status"],
                                "additionalProperties": False,
                            },
                        }
                    },
                    "required": ["todos"],
                    "additionalProperties": False,
                },
                requires_approval=False,
                timeout_s=10.0,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="create_goal",
                description="Create this session's persisted multi-round goal. Use only when the user asks for a long-running objective.",
                parameters={
                    "type": "object",
                    "properties": {
                        "objective": {"type": "string"},
                        "max_goal_rounds": {"type": "integer", "minimum": 1},
                    },
                    "required": ["objective"],
                    "additionalProperties": False,
                },
                requires_approval=False,
                timeout_s=10.0,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="get_goal",
                description="Read the current session goal.",
                parameters=no_args,
                requires_approval=False,
                timeout_s=10.0,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="update_goal",
                description="Update goal phase or objective; complete/blocked should reflect verified evidence.",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["edit", "pause", "resume", "complete", "blocked"],
                        },
                        "objective": {"type": "string"},
                        "blocked_reason": {"type": "string"},
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
                requires_approval=False,
                timeout_s=10.0,
                provider=PLUGIN_ID,
            ),
        ]

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        session_id = str((context or {}).get("session_id") or "")
        if not session_id:
            raise ValueError("agent state 工具需要 session_id")
        if name == "todo_write":
            raw = arguments.get("todos")
            if not isinstance(raw, list):
                raise ValueError("todos 必须是数组")
            try:
                todos = [TodoItem.model_validate(item) for item in raw]
            except ValidationError as exc:
                raise ValueError(f"todos 参数非法：{exc}") from exc
            if len({todo.id for todo in todos}) != len(todos):
                raise ValueError("todo id 必须唯一")
            saved = self._store.replace_todos(session_id, todos)
            return ToolResult(
                value=json.dumps([t.model_dump() for t in saved], ensure_ascii=False),
                meta={"todos": [t.model_dump() for t in saved], "count": len(saved)},
            )
        goal = self._store.get_goal(session_id)
        if name == "create_goal":
            objective = str(arguments.get("objective") or "").strip()
            if not objective:
                raise ValueError("objective 不能为空")
            max_rounds = arguments.get("max_goal_rounds")
            goal = Goal(
                objective=objective,
                max_rounds=int(max_rounds) if max_rounds is not None else None,
            )
            self._store.save_goal(session_id, goal)
        elif name == "get_goal":
            if goal is None:
                raise ValueError("当前会话没有 goal")
        elif name == "update_goal":
            if goal is None:
                raise ValueError("当前会话没有 goal；先 create_goal")
            action = str(arguments.get("action") or "")
            if action == "edit":
                objective = str(arguments.get("objective") or "").strip()
                if not objective:
                    raise ValueError("edit 需要 objective")
                goal = goal.model_copy(update={"objective": objective})
            elif action == "pause":
                goal = goal.model_copy(update={"phase": "paused"})
            elif action == "resume":
                goal = goal.model_copy(update={"phase": "active"})
            elif action == "complete":
                goal = goal.model_copy(update={"phase": "complete"})
            elif action == "blocked":
                goal = goal.model_copy(
                    update={
                        "phase": "blocked",
                        "blocked_reason": arguments.get("blocked_reason") or "blocked",
                    }
                )
            else:
                raise ValueError(f"未知 goal action：{action}")
            self._store.save_goal(session_id, goal)
        else:
            raise KeyError(f"未知 agent state 工具：{name}")
        return ToolResult(
            value=json.dumps(goal.model_dump(), ensure_ascii=False), meta={"goal": goal.model_dump()}
        )


class Plugin(PluginBase):
    config_model = Config

    def __init__(self) -> None:
        self._conn: Any = None
        self._state: AgentState | None = None
        self._provider: AgentStateProvider | None = None

    async def setup(self, ctx: Any) -> None:
        conn = ctx.storage.sqlite(name=ctx.config.db_name)
        try:
            migrate(conn, ctx.plugin_id, Path(__file__).parent / "migrations")
        except Exception:
            conn.close()
            raise
        self._conn = conn
        store = AgentStateStore(conn)
        self._state = AgentState(store)
        self._provider = AgentStateProvider(store)
        ctx.capabilities.provide("agent_state", self._state, priority=10)
        ctx.capabilities.provide("tool_provider", self._provider, priority=40)

    async def teardown(self) -> None:
        self._state = None
        self._provider = None
        if self._conn is not None:
            self._conn.close()
            self._conn = None


__all__ = ["AgentState", "AgentStateProvider", "AgentStateStore", "Config", "Goal", "Plugin", "TodoItem"]

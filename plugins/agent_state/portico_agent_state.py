"""agent.state：会话级 todo / goal 工具、goal round 驱动与 prompt 状态。

goal 的语义对齐 DSH 的 `dsh-goal` + `dsh-goal-round-driver`：

- phase / rounds / max_rounds / revision 持久化；调用方用 `id + revision` 做
  compare-and-set，陈旧视图会被拒绝；
- 「自动续行」权限是**进程本地**的（armed），插件重载或进程重启后全部 disarmed，
  必须由人在顶层轮次里显式 resume——驱动器不会自行复活工作；
- 只有 `phase=active` 且 armed、且还有轮次额度时，api.v1 才会在 turn.end 后
  以**新的 user turn** 排入下一轮；每轮注入的是 `user` 角色的
  `<goal_round>` 指令块（对齐 DSH 的 idle/new-turn driver），不是隐藏的
  system 提醒；
- `max_rounds=0` 表示不设固定轮次上限：续行由单轮 token/费用预算和用户停止兜底；
  显式正数才是可选硬上限；
- 模型自己报 blocker 需要同一理由连续若干轮（`blocked_after_rounds`，默认 3），
  否则会被机械拒绝，避免一遇到困难就 blocked。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from portico.kernel.storage import migrate
from portico.kernel.tooling import ToolResult, ToolSpec
from portico.sdk import PluginBase

PLUGIN_ID = "agent.state"
TodoStatus = Literal["pending", "in_progress", "completed"]
GoalPhase = Literal["active", "paused", "complete", "blocked"]

#: 默认不设固定轮次上限：0 = 不限，由单轮预算 / 用户停止兜底。
DEFAULT_MAX_GOAL_ROUNDS = 0
#: DSH `dsh-tool-goal` 的 blocker 连续轮数默认值。
DEFAULT_BLOCKED_AFTER_ROUNDS = 3
#: 账本里最多保留多少条已定决策（压缩后常驻，太多会自己变成负担）。
DECISION_KEEP = 20
#: 每轮注入给模型的决策条数与字符上限。
DECISION_RENDER_LIMIT = 6
DECISION_RENDER_CHARS = 600

#: 上游因输出长度截断时的 finish_reason：对齐 DSH，这种情况直接停用续行。
_MAX_TOKEN_REASONS = frozenset({"length", "max_tokens", "max-tokens", "max_output_tokens"})


class TodoItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    content: str
    status: TodoStatus = "pending"
    #: 父任务 id；空表示顶层任务。用于把大任务拆成可检查的子任务。
    parent_id: str | None = None
    #: 同一父任务下的相对工作量；只影响进度展示，不影响执行顺序。
    weight: float = 1.0


class Goal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = ""
    objective: str
    phase: GoalPhase = "active"
    rounds_started: int = 0
    #: 0 = 不设固定轮次上限；正数为可选硬上限（create/edit 时显式指定）。
    max_rounds: int = DEFAULT_MAX_GOAL_ROUNDS
    revision: int = 1
    blocked_reason: str | None = None
    blocked_code: str | None = None
    #: 同一理由连续报 blocker 的轮数（内部策略，不直接给模型）。
    blocked_streak: int = 0
    blocked_last_round: int = 0


class Decision(BaseModel):
    """一条已拍板的结论：压缩后仍随决策账本常驻（不参与摘要）。"""

    model_config = ConfigDict(extra="forbid")
    id: str
    content: str
    #: 这条决策涉及的文件（相对路径）；只用来给模型定位，不做校验。
    files: list[str] = []


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    db_name: str = "agent_state.db"
    #: 未显式指定上限时 create_goal 用的轮次上限；0 = 不设固定上限（默认）。
    default_max_goal_rounds: int = DEFAULT_MAX_GOAL_ROUNDS
    #: 模型自行报 blocked 前，同一理由至少要连续出现的轮数。
    blocked_after_rounds: int = DEFAULT_BLOCKED_AFTER_ROUNDS


class AgentStateStore:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    # ---------- decisions ----------

    def add_decision(
        self, session_id: str, *, content: str, files: list[str] | None = None
    ) -> Decision:
        decision = Decision(
            id=f"dec_{uuid4().hex[:12]}",
            content=content,
            files=[str(path) for path in (files or []) if str(path).strip()],
        )
        with self._conn:
            self._conn.execute(
                "INSERT INTO decisions (session_id, id, content, files_json)"
                " VALUES (?, ?, ?, ?)",
                (
                    session_id,
                    decision.id,
                    decision.content,
                    json.dumps(decision.files, ensure_ascii=False),
                ),
            )
            # 账本只留最近 N 条：决策太多就自己变成需要被压的东西了。
            self._conn.execute(
                "DELETE FROM decisions WHERE session_id = ? AND id NOT IN ("
                " SELECT id FROM decisions WHERE session_id = ? ORDER BY created_at DESC, rowid DESC"
                " LIMIT ?)",
                (session_id, session_id, DECISION_KEEP),
            )
        return decision

    def list_decisions(self, session_id: str) -> list[Decision]:
        rows = self._conn.execute(
            "SELECT id, content, files_json FROM decisions"
            " WHERE session_id = ? ORDER BY created_at ASC, rowid ASC",
            (session_id,),
        ).fetchall()
        decisions: list[Decision] = []
        for row in rows:
            try:
                files = json.loads(row["files_json"] or "[]")
            except (TypeError, ValueError):
                files = []
            decisions.append(
                Decision(
                    id=str(row["id"]),
                    content=str(row["content"]),
                    files=[str(path) for path in files] if isinstance(files, list) else [],
                )
            )
        return decisions

    def replace_todos(self, session_id: str, todos: list[TodoItem]) -> list[TodoItem]:
        with self._conn:
            self._conn.execute("DELETE FROM todos WHERE session_id = ?", (session_id,))
            for position, todo in enumerate(todos):
                self._conn.execute(
                    "INSERT INTO todos"
                    " (session_id, position, id, content, status, parent_id, weight, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
                    (
                        session_id,
                        position,
                        todo.id,
                        todo.content,
                        todo.status,
                        todo.parent_id,
                        todo.weight,
                    ),
                )
        return todos

    def list_todos(self, session_id: str) -> list[TodoItem]:
        rows = self._conn.execute(
            "SELECT id, content, status, parent_id, weight FROM todos"
            " WHERE session_id = ? ORDER BY position ASC",
            (session_id,),
        ).fetchall()
        return [
            TodoItem(
                id=row["id"],
                content=row["content"],
                status=row["status"],
                parent_id=row["parent_id"],
                weight=float(row["weight"] or 1.0),
            )
            for row in rows
        ]

    def get_goal(self, session_id: str) -> Goal | None:
        row = self._conn.execute("SELECT * FROM goals WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            return None
        columns = set(row.keys())
        return Goal(
            id=str(row["id"] or session_id),
            objective=row["objective"],
            phase=row["phase"],
            rounds_started=int(row["rounds_started"]),
            # 0 / NULL 都表示不设固定轮次上限；旧库里的 256/40 原样保留为可选硬上限。
            max_rounds=int(row["max_rounds"] or 0),
            revision=int(row["revision"] or 1),
            blocked_reason=row["blocked_reason"],
            blocked_code=row["blocked_code"] if "blocked_code" in columns else None,
            blocked_streak=int(row["blocked_streak"] or 0) if "blocked_streak" in columns else 0,
            blocked_last_round=(
                int(row["blocked_last_round"] or 0) if "blocked_last_round" in columns else 0
            ),
        )

    def save_goal(self, session_id: str, goal: Goal) -> Goal:
        now = datetime.now(UTC).isoformat()
        with self._conn:
            self._conn.execute(
                "INSERT INTO goals"
                " (session_id, id, objective, phase, rounds_started, max_rounds, revision,"
                "  blocked_reason, blocked_code, blocked_streak, blocked_last_round,"
                "  created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id) DO UPDATE SET id=excluded.id,"
                " objective=excluded.objective, phase=excluded.phase,"
                " rounds_started=excluded.rounds_started, max_rounds=excluded.max_rounds,"
                " revision=excluded.revision, blocked_reason=excluded.blocked_reason,"
                " blocked_code=excluded.blocked_code, blocked_streak=excluded.blocked_streak,"
                " blocked_last_round=excluded.blocked_last_round,"
                " updated_at=excluded.updated_at",
                (
                    session_id,
                    goal.id,
                    goal.objective,
                    goal.phase,
                    goal.rounds_started,
                    goal.max_rounds,
                    goal.revision,
                    goal.blocked_reason,
                    goal.blocked_code,
                    goal.blocked_streak,
                    goal.blocked_last_round,
                    now,
                    now,
                ),
            )
        return goal

    def delete_goal(self, session_id: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM goals WHERE session_id = ?", (session_id,))


def render_goal_round(goal: Goal, round_no: int) -> str:
    """模型看到的一轮续行指令：对齐 DSH `dsh-goal-round-driver/src/prompt.ts`。"""
    round_line = (
        f"{round_no}/{goal.max_rounds}"
        if goal.max_rounds > 0
        else f"{round_no} (no fixed limit)"
    )
    return (
        "<goal_round>\n"
        f"Objective: {json.dumps(goal.objective, ensure_ascii=False)}\n"
        f"Round: {round_line}\n\n"
        "Continue working toward the objective in this same session. Treat the current workspace, "
        "tool results, and durable session state as authoritative; inspect them instead of assuming "
        "earlier narration is still current. If the work is still one large item, first split it "
        "into a task tree with todo_write (parent_id for child tasks); otherwise update the existing "
        "tree at meaningful checkpoints. Make concrete progress and verify the result. Before "
        "claiming completion, gather evidence that the whole objective is achieved, read the current "
        "goal, and mark it complete. If work remains, leave the goal active for the next round. Follow "
        "the configured goal-tool policy before reporting a blocker.\n"
        "</goal_round>"
    )


class AgentState:
    plugin_id = PLUGIN_ID

    def __init__(
        self,
        store: AgentStateStore,
        *,
        default_max_rounds: int = DEFAULT_MAX_GOAL_ROUNDS,
        blocked_after_rounds: int = DEFAULT_BLOCKED_AFTER_ROUNDS,
    ) -> None:
        self._store = store
        # 0 是合法值：不设固定轮次上限。
        self._default_max_rounds = max(0, int(default_max_rounds))
        self._blocked_after_rounds = max(1, int(blocked_after_rounds))
        #: 续行权限是进程本地的：插件重载/进程重启后这里为空（全部 disarmed）。
        self._armed: set[str] = set()

    # ---------- todos ----------

    def list_todos(self, session_id: str) -> list[TodoItem]:
        return self._store.list_todos(session_id)

    def write_todos(self, session_id: str, todos: list[TodoItem]) -> list[TodoItem]:
        self._validate_todo_tree(todos)
        return self._store.replace_todos(session_id, todos)

    # ---------- decisions ----------

    def add_decision(
        self, session_id: str, *, content: str, files: list[str] | None = None
    ) -> Decision:
        text = " ".join(str(content).split()).strip()
        if not text:
            raise ValueError("决策内容不能为空")
        return self._store.add_decision(session_id, content=text, files=files)

    def list_decisions(self, session_id: str) -> list[Decision]:
        return self._store.list_decisions(session_id)

    def render_decisions(self, session_id: str) -> str:
        """每轮注入的决策块：只给最近的几条，太长就截断。"""
        decisions = self.list_decisions(session_id)
        if not decisions:
            return ""
        lines = ["## 已定决策（定过的结论；除非用户改口，不要再推翻重来）"]
        for decision in decisions[-DECISION_RENDER_LIMIT:]:
            suffix = f"（{', '.join(decision.files[:3])}）" if decision.files else ""
            lines.append(f"- {decision.content}{suffix}")
        text = "\n".join(lines)
        if len(text) <= DECISION_RENDER_CHARS:
            return text
        return text[: DECISION_RENDER_CHARS - 1] + "…"

    @staticmethod
    def _validate_todo_tree(todos: list[TodoItem]) -> None:
        """拒绝悬空父任务、自引用、环和非法 weight，避免把坏计划写进库。"""
        by_id = {todo.id: todo for todo in todos}
        if len(by_id) != len(todos):
            raise ValueError("todo id 必须唯一")
        for todo in todos:
            if not todo.id.strip() or not todo.content.strip():
                raise ValueError("todo id/content 不能为空")
            if not (todo.weight > 0):
                raise ValueError("todo weight 必须大于 0")
            if todo.parent_id is None:
                continue
            if todo.parent_id == todo.id:
                raise ValueError(f"todo {todo.id} 不能把自己作为父任务")
            if todo.parent_id not in by_id:
                raise ValueError(f"todo {todo.id} 的父任务 {todo.parent_id} 不在列表里")
            seen = {todo.id}
            parent = todo.parent_id
            while parent is not None:
                if parent in seen:
                    raise ValueError(f"todo 任务树存在环：{todo.id}")
                seen.add(parent)
                parent = by_id[parent].parent_id if parent in by_id else None

    def render_todos(self, session_id: str) -> str:
        todos = self.list_todos(session_id)
        if not todos:
            return ""
        marks = {"pending": "[ ]", "in_progress": "[~]", "completed": "[x]"}
        children: dict[str | None, list[TodoItem]] = {}
        for todo in todos:
            children.setdefault(todo.parent_id, []).append(todo)
        completed = sum(1 for todo in todos if todo.status == "completed")
        lines = [f"## Current todos ({completed}/{len(todos)} completed)"]

        def walk(parent_id: str | None, depth: int) -> None:
            for todo in children.get(parent_id, []):
                indent = "  " * min(depth, 8)
                lines.append(f"{indent}- {marks[todo.status]} {todo.content}")
                walk(todo.id, depth + 1)

        walk(None, 0)
        return "\n".join(lines)

    # ---------- goal：读 ----------

    def get_goal(self, session_id: str) -> Goal | None:
        return self._store.get_goal(session_id)

    def is_armed(self, session_id: str) -> bool:
        return session_id in self._armed

    def goal_view(self, session_id: str) -> dict[str, Any]:
        """工具返回值：没有 goal 时是 `{"goal": null}`（对齐 DSH）。"""
        goal = self.get_goal(session_id)
        if goal is None:
            return {"goal": None}
        return {"goal": self._goal_payload(goal, self.is_armed(session_id))}

    def _goal_payload(self, goal: Goal, armed: bool) -> dict[str, Any]:
        return {
            "id": goal.id,
            "revision": goal.revision,
            "objective": goal.objective,
            "phase": goal.phase,
            "rounds_started": goal.rounds_started,
            "max_rounds": goal.max_rounds,
            "max_rounds_label": "unlimited" if goal.max_rounds <= 0 else str(goal.max_rounds),
            "blocked_code": goal.blocked_code,
            "blocked_reason": goal.blocked_reason,
            "continuation": "armed" if armed else "disarmed",
        }

    def render_goal(self, session_id: str) -> str:
        goal = self.get_goal(session_id)
        if goal is None:
            return ""
        armed = self.is_armed(session_id)
        lines = [
            "## Current goal",
            f"- id: {goal.id}",
            f"- revision: {goal.revision}",
            f"- objective: {goal.objective}",
            f"- phase: {goal.phase}",
            f"- rounds: {goal.rounds_started}/"
            f"{goal.max_rounds if goal.max_rounds > 0 else 'unlimited'}",
            f"- continuation: {'armed' if armed else 'disarmed'}",
        ]
        if goal.blocked_code or goal.blocked_reason:
            lines.append(f"- blocked: {goal.blocked_code or 'unknown'} — {goal.blocked_reason or ''}")
        return "\n".join(lines)

    # ---------- goal：写 ----------

    def _save(self, session_id: str, goal: Goal) -> Goal:
        return self._store.save_goal(session_id, goal)

    def create_goal(
        self, session_id: str, *, objective: str, max_rounds: int | None = None
    ) -> Goal:
        """创建并 arm。未完成的旧 goal 必须先 edit/pause/block/clear。"""
        existing = self.get_goal(session_id)
        if existing is not None and existing.phase != "complete":
            raise ValueError(
                f"已有未完成的 goal（phase={existing.phase}）；先 edit/pause/block/clear 它，"
                "或等它 complete 之后再创建"
            )
        if max_rounds is None:
            rounds = self._default_max_rounds
        else:
            rounds = int(max_rounds)
            if rounds < 0:
                raise ValueError("max_goal_rounds 不能为负数；0 表示不设固定轮次上限")
        goal = Goal(
            id=uuid4().hex,
            objective=objective,
            phase="active",
            rounds_started=0,
            max_rounds=rounds,
            revision=1,
        )
        self._save(session_id, goal)
        self._armed.add(session_id)
        return goal

    def update_goal(
        self,
        session_id: str,
        *,
        goal_id: str,
        revision: int,
        action: str,
        objective: str | None = None,
        max_rounds: int | None = None,
        blocked_reason: str | None = None,
        human: bool = True,
        goal_round: bool = False,
    ) -> Goal:
        """compare-and-set 更新；权限与 blocker 策略对齐 DSH `dsh-tool-goal`。"""
        goal = self.get_goal(session_id)
        if goal is None:
            raise ValueError("当前会话没有 goal；先 create_goal")
        if goal_id and goal_id != goal.id:
            raise ValueError(f"goal_id 不匹配：当前是 {goal.id}")
        if int(revision) != goal.revision:
            raise ValueError(f"goal revision 已变化（当前 {goal.revision}）；先 get_goal 再更新")

        if action == "edit":
            self._require_human(human, action)
            objective = (objective or "").strip()
            # 区分「没传」（None，不修改）与「显式传 0」（取消上限）。
            rounds: int | None = None
            if max_rounds is not None:
                rounds = int(max_rounds)
                if rounds < 0:
                    raise ValueError("max_goal_rounds 不能为负数；0 表示取消固定轮次上限")
            if not objective and rounds is None:
                raise ValueError("edit 至少需要一个有效替换值（objective 或 max_goal_rounds）")
            changes: dict[str, Any] = {}
            if objective:
                changes["objective"] = objective
            if rounds is not None:
                changes["max_rounds"] = rounds
        elif action == "pause":
            self._require_human(human, action)
            changes = {"phase": "paused"}
        elif action == "resume":
            self._require_human(human, action)
            if goal.phase == "paused":
                raise ValueError("paused goal 只能由用户通过 /goal resume 恢复")
            if goal.phase not in ("active", "blocked"):
                raise ValueError(f"goal 处于 {goal.phase}，不能 resume")
            if goal.max_rounds > 0 and goal.rounds_started >= goal.max_rounds:
                raise ValueError("轮次额度已用完，resume 也没有容量")
            changes = {"phase": "active", "blocked_reason": None, "blocked_code": None}
        elif action == "complete":
            if not (human or goal_round):
                raise ValueError("complete 只能在用户轮次或 goal round 里调用")
            changes = {"phase": "complete"}
        elif action == "blocked":
            if not (human or goal_round):
                raise ValueError("blocked 只能在用户轮次或 goal round 里调用")
            changes = self._blocked_changes(
                session_id, goal, blocked_reason=blocked_reason, human=human
            )
        else:
            raise ValueError(f"未知 goal action：{action}")

        updated = goal.model_copy(update={**changes, "revision": goal.revision + 1})
        self._save(session_id, updated)
        if updated.phase in ("complete", "blocked", "paused"):
            self._armed.discard(session_id)
        elif updated.phase == "active" and action == "resume":
            self._armed.add(session_id)
        return updated

    def _blocked_changes(
        self,
        session_id: str,
        goal: Goal,
        *,
        blocked_reason: str | None,
        human: bool,
    ) -> dict[str, Any]:
        reason = (blocked_reason or "").strip()
        if not reason:
            raise ValueError("blocked 需要非空的 blocked_reason")
        if human:
            return {
                "phase": "blocked",
                "blocked_reason": reason,
                "blocked_code": "human",
                "blocked_streak": 0,
            }
        round_no = goal.rounds_started
        same_reason = reason == goal.blocked_reason
        streak = goal.blocked_streak + 1 if same_reason else 1
        if same_reason and goal.blocked_last_round == round_no:
            streak = max(1, goal.blocked_streak)
        if streak < self._blocked_after_rounds:
            # 先把计数落盘（不涨 revision），下一轮继续累计。
            self._save(
                session_id,
                goal.model_copy(
                    update={
                        "blocked_streak": streak,
                        "blocked_last_round": round_no,
                        "blocked_reason": reason,
                    }
                ),
            )
            raise ValueError(
                f"同一 blocker 需要连续 {self._blocked_after_rounds} 轮才能上报"
                f"（当前 {streak} 轮）；先继续尝试或换一条路径，不要提前 blocked"
            )
        return {
            "phase": "blocked",
            "blocked_reason": reason,
            "blocked_code": "model-reported",
            "blocked_streak": streak,
        }

    @staticmethod
    def _require_human(human: bool, action: str) -> None:
        if not human:
            raise ValueError(f"{action} 只能在用户直接发起的轮次里调用")

    def resume_for_human(self, session_id: str) -> Goal:
        """`/goal resume`：active-but-disarmed 或 blocked 重新启用；paused 也由人恢复。"""
        goal = self.get_goal(session_id)
        if goal is None:
            raise ValueError("当前会话没有 goal")
        if goal.phase == "complete":
            raise ValueError("goal 已完成，不能 resume")
        if goal.max_rounds > 0 and goal.rounds_started >= goal.max_rounds:
            raise ValueError("轮次额度已用完")
        updated = goal.model_copy(
            update={
                "phase": "active",
                "blocked_reason": None,
                "blocked_code": None,
                "blocked_streak": 0,
                "revision": goal.revision + 1,
            }
        )
        self._save(session_id, updated)
        self._armed.add(session_id)
        return updated

    def rearm_active(self, session_id: str) -> Goal | None:
        """自动续行兜底：只重新 arm 仍 active 的 goal，不复活 paused/blocked。

        用于「用户又发了一条消息，todo 还没做完」：goal 是 active 但进程重启/
        插件重载后 disarmed，人类这次输入可以重新授权，而不需要再点一次恢复。
        """
        goal = self.get_goal(session_id)
        if goal is None or goal.phase != "active":
            return None
        if goal.max_rounds > 0 and goal.rounds_started >= goal.max_rounds:
            return None
        self._armed.add(session_id)
        return goal

    def pause_for_human(self, session_id: str) -> Goal:
        goal = self.get_goal(session_id)
        if goal is None:
            raise ValueError("当前会话没有 goal")
        updated = goal.model_copy(update={"phase": "paused", "revision": goal.revision + 1})
        self._save(session_id, updated)
        self._armed.discard(session_id)
        return updated

    def clear_goal(self, session_id: str) -> None:
        self._store.delete_goal(session_id)
        self._armed.discard(session_id)

    # ---------- goal round driver ----------

    def next_goal_round(self, session_id: str, *, finish_reason: str | None) -> dict[str, Any] | None:
        """turn 结束时的续行决策。

        返回 `{"action": "continue", ...}` 时由 api.v1 在 turn.end 后把
        `<goal_round>` 作为新的 user turn 排进收件箱；
        返回 `{"action": "blocked", ...}` 只用于留痕（轮次额度用完时写 blocker）；
        返回 None 表示这一轮就结束。
        """
        goal = self.get_goal(session_id)
        if goal is None:
            return None
        if finish_reason in _MAX_TOKEN_REASONS:
            # 对齐 DSH：max tokens 结束不续行，直接停用续行权限。
            self._armed.discard(session_id)
            return None
        if goal.phase != "active" or session_id not in self._armed:
            return None
        if goal.max_rounds > 0 and goal.rounds_started >= goal.max_rounds:
            message = f"Goal reached its configured limit of {goal.max_rounds} rounds."
            self._save(
                session_id,
                goal.model_copy(
                    update={
                        "phase": "blocked",
                        "blocked_code": "round-limit",
                        "blocked_reason": message,
                        "revision": goal.revision + 1,
                    }
                ),
            )
            self._armed.discard(session_id)
            return {"action": "blocked", "code": "round-limit", "message": message}

        # 上一轮没有报 blocked：连续计数归零。
        if goal.blocked_last_round < goal.rounds_started:
            goal = goal.model_copy(update={"blocked_streak": 0})
        round_no = goal.rounds_started + 1
        updated = goal.model_copy(
            update={"rounds_started": round_no, "revision": goal.revision + 1}
        )
        self._save(session_id, updated)
        return {
            "action": "continue",
            "round": round_no,
            "max_rounds": updated.max_rounds,
            "prompt": render_goal_round(updated, round_no),
        }

    def pause_on_cancel(self, session_id: str) -> None:
        """用户取消进行中的轮次：暂停 goal（对齐 DSH 的 cancel → pause）。"""
        goal = self.get_goal(session_id)
        if goal is None or goal.phase != "active":
            return
        self._save(
            session_id,
            goal.model_copy(update={"phase": "paused", "revision": goal.revision + 1}),
        )

    def block_for_degenerate(self, session_id: str, *, reason: str) -> None:
        """模型输出退化时把 goal 置为 blocked，避免下一轮继续复制坏输出。"""
        goal = self.get_goal(session_id)
        if goal is None or goal.phase != "active":
            return
        self._save(
            session_id,
            goal.model_copy(
                update={
                    "phase": "blocked",
                    "blocked_code": "output-degenerate",
                    "blocked_reason": reason,
                    "revision": goal.revision + 1,
                }
            ),
        )
        self._armed.discard(session_id)

class AgentStateProvider:
    plugin_id = PLUGIN_ID

    def __init__(self, state: AgentState) -> None:
        self._state = state

    def tools(self) -> list[ToolSpec]:
        no_args = {"type": "object", "properties": {}, "additionalProperties": False}
        return [
            ToolSpec(
                name="record_decision",
                description=(
                    "Record one conclusion that has been decided, so it survives context "
                    "compaction. Use it only after a decision is actually settled (approach, "
                    "schema, boundary, trade-off), one sentence, and name the files it "
                    "touches. Do not record guesses or work in progress. If the user changes "
                    "a decision, record the new one; the latest wins."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "One-line conclusion, e.g. 'tiers picks by input length; no min_input field'.",
                        },
                        "files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Files this decision touches (workspace-relative), optional.",
                        },
                    },
                    "required": ["content"],
                    "additionalProperties": False,
                },
                requires_approval=False,
                timeout_s=10.0,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="todo_write",
                description=(
                    "Replace this session's task tree. Before substantive multi-step work, group "
                    "work by deliverable and split large steps into checkable child tasks; set "
                    "parent_id to the parent task id. Keep one leaf in_progress at a time, and "
                    "mark completed only after verification. One item = one outcome you can "
                    "decide done: never bundle an already-done part with a part that waits on the "
                    "user — anything awaiting user confirmation is its own item, so it can be "
                    "closed as soon as the user answers. Close items as soon as they are done, "
                    "including in the round that finishes the work."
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
                                    "parent_id": {
                                        "type": ["string", "null"],
                                        "description": "Parent task id; null/omitted for a top-level task.",
                                    },
                                    "weight": {
                                        "type": "number",
                                        "exclusiveMinimum": 0,
                                        "description": "Relative effort among siblings; default 1.",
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
                description=(
                    "Create this session's persisted long-running goal and enable automatic "
                    "continuation. Only call it from a turn the user directly asked for, and only "
                    "for work that needs many rounds."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "objective": {"type": "string"},
                        "max_goal_rounds": {
                            "type": "integer",
                            "minimum": 0,
                            "description": (
                                "0 或省略 = 不设固定轮次上限，由单轮预算/用户停止兜底；"
                                "正数为可选硬上限。"
                            ),
                        },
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
                description="Read the current session goal (null when there is none).",
                parameters=no_args,
                requires_approval=False,
                timeout_s=10.0,
                provider=PLUGIN_ID,
            ),
            ToolSpec(
                name="update_goal",
                description=(
                    "Update the goal with its exact id and revision. complete/blocked must reflect "
                    "verified evidence; a model-reported blocker is rejected until the same reason "
                    "has persisted for several rounds."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "goal_id": {"type": "string"},
                        "revision": {"type": "integer", "minimum": 1},
                        "action": {
                            "type": "string",
                            "enum": ["edit", "pause", "resume", "complete", "blocked"],
                        },
                        "objective": {"type": "string"},
                        "max_goal_rounds": {
                            "type": "integer",
                            "minimum": 0,
                            "description": (
                                "传 0 取消固定轮次上限；省略则不修改；正数为可选硬上限。"
                            ),
                        },
                        "blocked_reason": {"type": "string"},
                    },
                    "required": ["goal_id", "revision", "action"],
                    "additionalProperties": False,
                },
                requires_approval=False,
                timeout_s=10.0,
                provider=PLUGIN_ID,
            ),
        ]

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        context = context or {}
        session_id = str(context.get("session_id") or "")
        if not session_id:
            raise ValueError("agent state 工具需要 session_id")
        human = bool(context.get("human"))
        goal_round = bool(context.get("goal_round"))
        if name == "todo_write":
            raw = arguments.get("todos")
            if not isinstance(raw, list):
                raise ValueError("todos 必须是数组")
            try:
                todos = [TodoItem.model_validate(item) for item in raw]
            except ValidationError as exc:
                raise ValueError(f"todos 参数非法：{exc}") from exc
            saved = self._state.write_todos(session_id, todos)
            return ToolResult(
                value=json.dumps([t.model_dump() for t in saved], ensure_ascii=False),
                meta={"todos": [t.model_dump() for t in saved], "count": len(saved)},
            )
        if name == "record_decision":
            files = arguments.get("files")
            if files is not None and not isinstance(files, list):
                raise ValueError("files 必须是数组")
            decision = self._state.add_decision(
                session_id,
                content=str(arguments.get("content") or ""),
                files=[str(path) for path in (files or [])],
            )
            return ToolResult(
                value=json.dumps(
                    {"decision": decision.model_dump(), "count": len(self._state.list_decisions(session_id))},
                    ensure_ascii=False,
                ),
                meta={"decision": decision.model_dump()},
            )
        if name == "create_goal":
            if not human:
                raise ValueError("create_goal 只能在用户直接发起的轮次里调用")
            objective = str(arguments.get("objective") or "").strip()
            if not objective:
                raise ValueError("objective 不能为空")
            max_rounds = arguments.get("max_goal_rounds")
            goal = self._state.create_goal(
                session_id,
                objective=objective,
                max_rounds=int(max_rounds) if max_rounds is not None else None,
            )
            return ToolResult(
                value=json.dumps(self._state.goal_view(session_id), ensure_ascii=False),
                meta={"goal": self._state._goal_payload(goal, self._state.is_armed(session_id))},
            )
        if name == "get_goal":
            return ToolResult(
                value=json.dumps(self._state.goal_view(session_id), ensure_ascii=False),
                meta=self._state.goal_view(session_id),
            )
        if name == "update_goal":
            if not (human or goal_round):
                raise ValueError("update_goal 只能在用户轮次或 goal round 里调用")
            goal = self._state.update_goal(
                session_id,
                goal_id=str(arguments.get("goal_id") or ""),
                revision=int(arguments.get("revision") or 0),
                action=str(arguments.get("action") or ""),
                objective=str(arguments.get("objective") or "") or None,
                max_rounds=(
                    int(arguments["max_goal_rounds"])
                    if arguments.get("max_goal_rounds") is not None
                    else None
                ),
                blocked_reason=(
                    str(arguments.get("blocked_reason") or "") or None
                ),
                human=human,
                goal_round=goal_round,
            )
            return ToolResult(
                value=json.dumps(self._state.goal_view(session_id), ensure_ascii=False),
                meta={"goal": self._state._goal_payload(goal, self._state.is_armed(session_id))},
            )
        raise KeyError(f"未知 agent state 工具：{name}")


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
        self._state = AgentState(
            store,
            default_max_rounds=ctx.config.default_max_goal_rounds,
            blocked_after_rounds=ctx.config.blocked_after_rounds,
        )
        self._provider = AgentStateProvider(self._state)
        ctx.capabilities.provide("agent_state", self._state, priority=10)
        ctx.capabilities.provide("tool_provider", self._provider, priority=40)

    async def teardown(self) -> None:
        self._state = None
        self._provider = None
        if self._conn is not None:
            self._conn.close()
            self._conn = None


__all__ = [
    "AgentState",
    "AgentStateProvider",
    "AgentStateStore",
    "Config",
    "Decision",
    "Goal",
    "Plugin",
    "TodoItem",
    "render_goal_round",
]

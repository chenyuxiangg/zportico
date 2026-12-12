"""agent.graph：图资产/运行态 SQLite 持久化（四张表，插件自持）。

表结构与语义见 `docs/design/zportico-with-graph.html` §9.1。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from portico.kernel.graph import CompiledGraph, EdgeState, NodeState


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


def _dump(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


class GraphStore:
    """图资产目录 + 会话绑定 + 节点/边运行态的读写。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # ---- graph_models ----

    def upsert_model(
        self,
        *,
        graph_id: str,
        name: str,
        version: str,
        dsl_json: str,
        graph_hash: str,
        source: str,
    ) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO graph_models (id, name, version, dsl_json, graph_hash, source, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET name=excluded.name, version=excluded.version,"
                " dsl_json=excluded.dsl_json, graph_hash=excluded.graph_hash,"
                " source=excluded.source, updated_at=excluded.updated_at",
                (graph_id, name, version, dsl_json, graph_hash, source, utcnow()),
            )

    def get_model(self, graph_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM graph_models WHERE id = ?", (graph_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def list_models(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM graph_models ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def delete_model(self, graph_id: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM graph_models WHERE id = ?", (graph_id,))

    # ---- session_graphs ----

    def bind_session(
        self,
        *,
        session_id: str,
        graph_model_id: str,
        graph_hash: str,
        dsl_json: str,
        status: str,
    ) -> None:
        now = utcnow()
        with self._conn:
            self._conn.execute(
                "INSERT INTO session_graphs"
                " (session_id, graph_model_id, graph_hash, dsl_json, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id) DO UPDATE SET graph_model_id=excluded.graph_model_id,"
                " graph_hash=excluded.graph_hash, dsl_json=excluded.dsl_json,"
                " status=excluded.status, updated_at=excluded.updated_at",
                (session_id, graph_model_id, graph_hash, dsl_json, status, now, now),
            )

    def get_binding(self, session_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM session_graphs WHERE session_id = ?", (session_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def set_status(self, session_id: str, status: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE session_graphs SET status = ?, updated_at = ? WHERE session_id = ?",
                (status, utcnow(), session_id),
            )

    def set_usage(self, session_id: str, usage_json: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE session_graphs SET usage_json = ?, updated_at = ? WHERE session_id = ?",
                (usage_json, utcnow(), session_id),
            )

    def unbind_session(self, session_id: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM session_graphs WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM graph_node_states WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM graph_edge_states WHERE session_id = ?", (session_id,))

    # ---- node / edge states ----

    def save_node_states(self, session_id: str, node_states: dict[str, NodeState]) -> None:
        now = utcnow()
        with self._conn:
            for node_id, state in node_states.items():
                self._conn.execute(
                    "INSERT INTO graph_node_states"
                    " (session_id, node_id, status, attempt, input_json, output_json, error, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(session_id, node_id) DO UPDATE SET status=excluded.status,"
                    " attempt=excluded.attempt, input_json=excluded.input_json,"
                    " output_json=excluded.output_json, error=excluded.error, updated_at=excluded.updated_at",
                    (
                        session_id,
                        node_id,
                        state.status.value,
                        state.attempt,
                        _dump(state.input),
                        _dump(state.output),
                        state.error,
                        now,
                    ),
                )

    def load_node_states(self, session_id: str) -> dict[str, dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM graph_node_states WHERE session_id = ?", (session_id,)
        ).fetchall()
        return {row["node_id"]: dict(row) for row in rows}

    def save_edge_states(
        self, session_id: str, graph: CompiledGraph, edge_states: dict[int, EdgeState]
    ) -> None:
        now = utcnow()
        with self._conn:
            for index, state in edge_states.items():
                edge = graph.edges[index]
                self._conn.execute(
                    "INSERT INTO graph_edge_states"
                    " (session_id, edge_index, edge_id, data_json, delivered, verdict_json, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(session_id, edge_index) DO UPDATE SET edge_id=excluded.edge_id,"
                    " data_json=excluded.data_json, delivered=excluded.delivered,"
                    " verdict_json=excluded.verdict_json, updated_at=excluded.updated_at",
                    (
                        session_id,
                        index,
                        edge.id,
                        _dump(state.data),
                        1 if state.delivered else 0,
                        _dump(state.verdict),
                        now,
                    ),
                )

    def load_edge_states(self, session_id: str) -> dict[int, dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM graph_edge_states WHERE session_id = ? ORDER BY edge_index",
            (session_id,),
        ).fetchall()
        return {int(row["edge_index"]): dict(row) for row in rows}

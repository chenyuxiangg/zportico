"""agent.graph：图资产存储 + 运行态持久化/恢复测试（M1）。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from portico.kernel.graph import GraphDefinition, NodeStatus
from portico.kernel.storage import migrate

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "agent_graph"
MIGRATIONS = PLUGIN_DIR / "migrations"


def graph_dict(*, side_effect: str | None = None, review: bool = False) -> dict:
    nodes = [
        {"id": "enter", "type": "enter"},
        {"id": "a", "type": "step", "step": "do a"},
        {"id": "b", "type": "step", "step": "do b"},
        {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
    ]
    if side_effect is not None:
        nodes[1]["side_effect"] = side_effect
    return {
        "id": "demo",
        "version": "1.0",
        "name": "demo",
        "review": {"enabled": review},
        "nodes": nodes,
        "edges": [
            {"id": "e1", "from": "enter", "to": "a"},
            {"id": "e2", "from": "a", "to": "b"},
            {"id": "e3", "from": "b", "to": "end"},
        ],
    }


@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    migrate(connection, "agent.graph", MIGRATIONS)
    yield connection
    connection.close()


@pytest.fixture
def store(conn, graph_store_cls):
    return graph_store_cls(conn)


@pytest.fixture
def service(store, graph_service_cls):
    return graph_service_cls(store)


def test_register_and_list(service):
    compiled = service.register_model(GraphDefinition.model_validate(graph_dict()))
    assert compiled.graph_id == "demo"
    assert service.get_model("demo") is not None
    models = service.list_models()
    assert len(models) == 1
    assert models[0]["id"] == "demo"
    assert models[0]["source"] == "api"


def test_bind_and_snapshot(service):
    service.register_model(GraphDefinition.model_validate(graph_dict()))
    run = service.bind("s1", "demo")
    assert run.node_states["enter"].status is NodeStatus.Ready
    snapshot = service.snapshot("s1")
    assert snapshot is not None
    assert snapshot["graph_id"] == "demo"
    assert snapshot["nodes"]["enter"]["status"] == "Ready"


def test_save_and_recover_full_flow(service):
    service.register_model(GraphDefinition.model_validate(graph_dict()))
    run = service.bind("s1", "demo")
    run.activate("enter")
    service.save_run("s1", run)
    run.complete("enter", {"x": 1})
    service.save_run("s1", run)
    recovered = service.run_for("s1")
    assert recovered is not None
    assert recovered.node_states["enter"].status is NodeStatus.Completed
    assert recovered.node_states["a"].status is NodeStatus.Ready


def test_recover_running_to_ready(service, conn):
    service.register_model(GraphDefinition.model_validate(graph_dict()))
    service.bind("s1", "demo")
    conn.execute(
        "UPDATE graph_node_states SET status = 'Running' WHERE session_id = ? AND node_id = ?",
        ("s1", "a"),
    )
    conn.commit()
    recovered = service.run_for("s1")
    assert recovered.node_states["a"].status is NodeStatus.Ready


def test_recover_non_idempotent_to_waiting_human(service, conn):
    service.register_model(
        GraphDefinition.model_validate(graph_dict(side_effect="non_idempotent"))
    )
    service.bind("s1", "demo")
    conn.execute(
        "UPDATE graph_node_states SET status = 'Running' WHERE session_id = ? AND node_id = ?",
        ("s1", "a"),
    )
    conn.commit()
    recovered = service.run_for("s1")
    assert recovered.node_states["a"].status is NodeStatus.WaitingHuman


def test_unbind_clears_run(service):
    service.register_model(GraphDefinition.model_validate(graph_dict()))
    service.bind("s1", "demo")
    service.unbind("s1")
    assert service.run_for("s1") is None
    assert service.snapshot("s1") is None


def test_load_from_paths(service, tmp_path: Path):
    (tmp_path / "demo.json").write_text(json.dumps(graph_dict()), encoding="utf-8")
    ids = service.load_from_paths([str(tmp_path)])
    assert ids == ["demo"]
    assert service.get_model("demo") is not None

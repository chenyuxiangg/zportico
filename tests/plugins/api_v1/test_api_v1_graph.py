"""api.v1 图模型路由契约测试：CRUD / 会话创建时绑图 / 快照。"""

from __future__ import annotations

from pathlib import Path

import httpx

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_API = REPO_ROOT / "plugins" / "api_v1"
PLUGIN_GRAPH = REPO_ROOT / "plugins" / "agent_graph"


def graph_dict() -> dict:
    return {
        "id": "demo",
        "version": "1.0",
        "name": "demo",
        "review": {"enabled": False},
        "nodes": [
            {"id": "enter", "type": "enter"},
            {"id": "a", "type": "step", "step": "do a"},
            {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
        ],
        "edges": [
            {"id": "e1", "from": "enter", "to": "a"},
            {"id": "e2", "from": "a", "to": "end"},
        ],
    }


async def make_client(harness):
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(PLUGIN_GRAPH)
        await harness.load(PLUGIN_API)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http


async def test_graph_model_crud_and_bind(make_harness):
    harness = make_harness()
    async for http in make_client(harness):
        created = await http.post("/api/v1/graph-models", json=graph_dict())
        assert created.status_code == 201
        assert created.json()["id"] == "demo"
        assert created.json()["node_count"] == 3

        listed = await http.get("/api/v1/graph-models")
        assert listed.status_code == 200
        assert [model["id"] for model in listed.json()["models"]] == ["demo"]

        detail = await http.get("/api/v1/graph-models/demo")
        assert detail.status_code == 200
        assert "dsl_json" in detail.json()

        session = await http.post(
            "/api/v1/sessions", json={"title": "t", "graph_model_id": "demo"}
        )
        assert session.status_code == 201
        session_id = session.json()["id"]

        snapshot = await http.get(f"/api/v1/sessions/{session_id}/graph")
        assert snapshot.status_code == 200
        assert snapshot.json()["graph_id"] == "demo"
        assert snapshot.json()["nodes"]["enter"]["status"] == "Ready"

        unbound = await http.delete(f"/api/v1/sessions/{session_id}/graph")
        assert unbound.status_code == 200
        gone = await http.get(f"/api/v1/sessions/{session_id}/graph")
        assert gone.status_code == 404

        deleted = await http.delete("/api/v1/graph-models/demo")
        assert deleted.status_code == 200
        missing = await http.get("/api/v1/graph-models/demo")
        assert missing.status_code == 404
    await harness.stop()


async def test_unknown_graph_on_session_create_rejected(make_harness):
    harness = make_harness()
    async for http in make_client(harness):
        response = await http.post(
            "/api/v1/sessions", json={"title": "t", "graph_model_id": "missing"}
        )
        assert response.status_code == 400
    await harness.stop()

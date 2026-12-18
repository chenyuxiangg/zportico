"""api.v1 的 MCP 设置面：注册表读写、工具发现、重载生效。

被测量对象是「设置页能点出来的那些端点」，所以这里既验证接口契约，也验证
真正的落盘（`mcp_servers.json`）与工具表同步（`/tools` 能看到 `mcp__*`）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"
TOOL_DIR = REPO_ROOT / "plugins" / "tool_runtime"
MCP_DIR = REPO_ROOT / "plugins" / "mcp_runtime"

SERVER_SCRIPT = '''
import json, sys

initialized = False

def send(payload):
    sys.stdout.write(json.dumps(payload) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    method = req.get("method")
    if "id" not in req:
        initialized = True
        continue
    rid = req["id"]
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05",
              "capabilities": {"tools": {}}, "serverInfo": {"name": "fake", "version": "0"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [
            {"name": "search", "description": "搜索",
             "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}}},
            {"name": "create", "description": "创建"}]}})
    elif method == "tools/call":
        send({"jsonrpc": "2.0", "id": rid, "result": {"content": [
            {"type": "text", "text": "called:" + req["params"]["name"]}]}})
    else:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no method"}})
'''


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    script = tmp_path / "server.py"
    script.write_text(SERVER_SCRIPT, encoding="utf-8")
    registry = tmp_path / "mcp_servers.json"
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        await harness.load(TOOL_DIR)
        await harness.load(MCP_DIR, config={"registry_path": str(registry)})
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8790") as http:
            yield http, harness, {"registry": registry, "script": script}
    await harness.stop()


def _server_body(script: Path, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"command": sys.executable, "args": [str(script)]}
    body.update(extra)
    return body


# ---------- 列表 ----------


async def test_list_mcp_servers_empty(client):
    http, _, ctx = client
    data = (await http.get("/api/v1/settings/mcp")).json()
    assert data["available"] is True
    assert data["items"] == []
    assert data["registry_path"] == str(ctx["registry"])
    assert data["tool_count"] == 0


# ---------- 新增 / 修改 ----------


async def test_put_mcp_server_persists_and_registers_tools(client):
    http, _, ctx = client
    body = {
        "server": _server_body(
            ctx["script"],
            tools=[{"name": "search", "description": "搜索"}],
            env={"TOKEN": "s3cret"},
        )
    }
    resp = await http.put("/api/v1/settings/mcp/jira", json=body)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["server"]["name"] == "jira"
    # 密钥不回显
    assert payload["server"]["env"] == {"TOKEN": "***"}
    assert payload["applied"]["reloaded"] == ["mcp.runtime"]

    on_disk = json.loads(ctx["registry"].read_text(encoding="utf-8"))
    assert on_disk["jira"]["tools"][0]["name"] == "search"
    assert on_disk["jira"]["env"] == {"TOKEN": "s3cret"}

    tools = (await http.get("/api/v1/tools")).json()["items"]
    assert "mcp__jira__search" in {item["name"] for item in tools}

    listing = (await http.get("/api/v1/settings/mcp")).json()
    assert listing["tool_count"] == 1
    assert listing["items"][0]["name"] == "jira"


async def test_put_mcp_server_keeps_env_placeholder(client):
    http, _, ctx = client
    await http.put(
        "/api/v1/settings/mcp/svc",
        json={"server": _server_body(ctx["script"], env={"TOKEN": "first"})},
    )
    await http.put(
        "/api/v1/settings/mcp/svc",
        json={"server": _server_body(ctx["script"], env={"TOKEN": "***"})},
    )
    on_disk = json.loads(ctx["registry"].read_text(encoding="utf-8"))
    assert on_disk["svc"]["env"] == {"TOKEN": "first"}


async def test_put_mcp_server_persists_transport_and_keeps_header_secret(client):
    """远程 server 的 transport 落盘，headers 的 *** 同样沿用旧值。"""
    http, _, ctx = client
    body = {
        "url": "https://mcp.example.com/mcp",
        "transport": "http",
        "headers": {"Authorization": "Bearer t0ken", "X-Trace": "1"},
        "timeout_ms": 45000,
    }
    first = await http.put("/api/v1/settings/mcp/remote", json={"server": body})
    assert first.status_code == 200
    on_disk = json.loads(ctx["registry"].read_text(encoding="utf-8"))
    assert on_disk["remote"]["url"] == "https://mcp.example.com/mcp"
    assert on_disk["remote"]["transport"] == "http"
    assert on_disk["remote"]["headers"]["Authorization"] == "Bearer t0ken"
    # 列表接口不能回显请求头里的令牌
    listing = (await http.get("/api/v1/settings/mcp")).json()
    item = next(one for one in listing["items"] if one["name"] == "remote")
    assert item["headers"] == {"Authorization": "***", "X-Trace": "***"}
    assert item["transport"] == "http"

    # 只改超时、请求头原样回传 *** → 已保存的令牌保留
    second = await http.put(
        "/api/v1/settings/mcp/remote",
        json={"server": {**body, "headers": {"Authorization": "***", "X-Trace": "***"}, "timeout_ms": 60000}},
    )
    assert second.status_code == 200
    again = json.loads(ctx["registry"].read_text(encoding="utf-8"))
    assert again["remote"]["headers"]["Authorization"] == "Bearer t0ken"
    assert again["remote"]["timeout_ms"] == 60000


async def test_put_mcp_server_rejects_inconsistent_transport(client):
    """http 传输没给 url：保存时就 400，而不是等到调用工具才报错。"""
    http, _, _ = client
    resp = await http.put(
        "/api/v1/settings/mcp/remote", json={"server": {"transport": "http", "args": []}}
    )
    assert resp.status_code == 400
    assert "必须填 url" in resp.json()["error"]["message"]


async def test_put_mcp_server_rejects_bad_name(client):
    http, _, ctx = client
    resp = await http.put("/api/v1/settings/mcp/Bad Name", json={"server": _server_body(ctx["script"])})
    assert resp.status_code == 400
    assert "非法" in resp.json()["error"]["message"]


async def test_put_mcp_server_requires_body_shape(client):
    http, _, _ = client
    resp = await http.put("/api/v1/settings/mcp/x", json={"nope": 1})
    assert resp.status_code == 400


# ---------- 工具发现 ----------


async def test_discover_writes_tools_back(client):
    http, _, ctx = client
    await http.put("/api/v1/settings/mcp/svc", json={"server": _server_body(ctx["script"])})
    resp = await http.post("/api/v1/settings/mcp/svc/discover")
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert [tool["name"] for tool in payload["tools"]] == ["search", "create"]
    assert payload["saved"] is True

    on_disk = json.loads(ctx["registry"].read_text(encoding="utf-8"))
    assert [tool["name"] for tool in on_disk["svc"]["tools"]] == ["search", "create"]
    tools = (await http.get("/api/v1/tools")).json()["items"]
    assert {"mcp__svc__search", "mcp__svc__create"} <= {item["name"] for item in tools}


async def test_discover_without_save(client):
    http, _, ctx = client
    await http.put("/api/v1/settings/mcp/svc", json={"server": _server_body(ctx["script"])})
    resp = await http.post("/api/v1/settings/mcp/svc/discover?save=false")
    assert resp.status_code == 200, resp.text
    assert resp.json()["saved"] is False
    on_disk = json.loads(ctx["registry"].read_text(encoding="utf-8"))
    assert on_disk["svc"].get("tools", []) == []


async def test_discover_unknown_server_404(client):
    http, _, _ = client
    resp = await http.post("/api/v1/settings/mcp/ghost/discover")
    assert resp.status_code == 404


async def test_discover_failure_is_400(client, tmp_path: Path):
    """server 起不来 → 400 且消息带原因，而不是 500。"""
    http, _, _ = client
    await http.put(
        "/api/v1/settings/mcp/broken",
        json={"server": {"command": "/nonexistent/mcp-server", "args": [], "timeout_ms": 1000}},
    )
    resp = await http.post("/api/v1/settings/mcp/broken/discover")
    assert resp.status_code == 400
    assert "拉取工具失败" in resp.json()["error"]["message"]


# ---------- 删除 ----------


async def test_delete_mcp_server(client):
    http, _, ctx = client
    await http.put(
        "/api/v1/settings/mcp/tmp",
        json={"server": _server_body(ctx["script"], tools=[{"name": "t"}])},
    )
    resp = await http.delete("/api/v1/settings/mcp/tmp")
    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted"] is True
    assert json.loads(ctx["registry"].read_text(encoding="utf-8")) == {}
    tools = (await http.get("/api/v1/tools")).json()["items"]
    assert "mcp__tmp__t" not in {item["name"] for item in tools}


async def test_delete_unknown_server_404(client):
    http, _, _ = client
    resp = await http.delete("/api/v1/settings/mcp/ghost")
    assert resp.status_code == 404


# ---------- 与工具运行时 / 图节点串联 ----------


async def test_discovered_tool_is_executable(client):
    """发现 → 写回 → 直接调 tools/call：验证整条链路（不是只写文件）。"""
    http, harness, ctx = client
    await http.put("/api/v1/settings/mcp/svc", json={"server": _server_body(ctx["script"])})
    await http.post("/api/v1/settings/mcp/svc/discover")
    runtime = harness.kernel.capabilities.get("mcp_runtime")
    result = await runtime.execute("mcp__svc__search", {"q": "x"}, context={})
    assert "called:search" in json.dumps(result, ensure_ascii=False)


async def test_resolve_respects_node_allowlist(client):
    http, harness, ctx = client
    await http.put("/api/v1/settings/mcp/svc", json={"server": _server_body(ctx["script"])})
    await http.post("/api/v1/settings/mcp/svc/discover")
    runtime = harness.kernel.capabilities.get("mcp_runtime")
    assert [spec.name for spec in runtime.resolve(["svc"], [])] == [
        "mcp__svc__create",
        "mcp__svc__search",
    ]
    only = runtime.resolve(["svc"], ["mcp__svc__search"])
    assert [spec.name for spec in only] == ["mcp__svc__search"]

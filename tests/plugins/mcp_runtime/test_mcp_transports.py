"""mcp.runtime 的 HTTP 传输测试：Streamable HTTP 与旧式 HTTP+SSE。

用 uvicorn 起一个真的本地 HTTP server（不是 mock）：传输层的坑几乎都在
「报文从网络上来」这一侧——SSE 分帧、会话 id 头、202 无响应体、POST 的响应
不在返回体里。mock 掉 httpx 这些就都测不到了。

两种传输共用一个假 server：
- `POST /mcp`（Streamable HTTP）：initialize 回 JSON 并给 `Mcp-Session-Id`；
  `tools/call` 故意回 SSE 流，验证「POST 的响应可能是事件流」这条分支。
- `GET /sse` + `POST /messages`（旧式 HTTP+SSE）：GET 先发 `endpoint` 事件，
  响应从 GET 流上回来。
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

SESSION_ID = "sess-42"


def _tool_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": payload.get("id"),
        "result": {
            "content": [
                {"type": "text", "text": f"ok:{payload['params']['name']}"},
            ]
        },
    }


def _tools_list(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": payload.get("id"),
        "result": {
            "tools": [
                {
                    "name": "search",
                    "description": "搜索",
                    "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
                }
            ]
        },
    }


def _sse(payload: dict[str, Any]) -> str:
    return f"event: message\ndata: {json.dumps(payload)}\n\n"


class FakeServer:
    """ASGI 层的假 MCP server，同时支持两种 HTTP 传输。"""

    def __init__(self) -> None:
        self.app = FastAPI()
        self.initialized = False
        self.seen_headers: dict[str, str] = {}
        self.endpoint_queue: asyncio.Queue[str] | None = None
        self._install()

    def _install(self) -> None:
        app = self.app

        @app.post("/mcp")
        async def streamable(request: Request) -> Any:
            payload = await request.json()
            for key in ("mcp-session-id", "mcp-protocol-version", "authorization"):
                value = request.headers.get(key)
                if value:
                    self.seen_headers[key] = value
            if "id" not in payload:  # 通知
                self.initialized = True
                return Response(status_code=202)
            method = payload.get("method")
            if method == "initialize":
                if not self.initialized:
                    return JSONResponse(
                        {
                            "jsonrpc": "2.0",
                            "id": payload["id"],
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "serverInfo": {"name": "fake", "version": "1"},
                            },
                        },
                        headers={"Mcp-Session-Id": SESSION_ID, "Mcp-Protocol-Version": "2025-03-26"},
                    )
                return JSONResponse(_tools_list(payload))
            if method == "tools/list":
                return JSONResponse(_tools_list(payload))
            if method == "tools/call":
                # 关键分支：POST 的响应是 SSE 流，而不是 JSON 返回体。
                return StreamingResponse(
                    iter([_sse(_tool_result(payload))]),
                    media_type="text/event-stream",
                )
            return JSONResponse(
                {"jsonrpc": "2.0", "id": payload["id"], "error": {"message": f"unknown {method}"}},
                status_code=400,
            )

        @app.get("/sse")
        async def legacy_stream(request: Request) -> Any:
            authorization = request.headers.get("authorization")
            if authorization:
                self.seen_headers["authorization"] = authorization
            queue: asyncio.Queue[str] = asyncio.Queue()
            self.endpoint_queue = queue

            async def events() -> Any:
                yield "event: endpoint\ndata: /messages\n\n"
                while True:
                    item = await queue.get()
                    if item == "__close__":
                        return
                    yield item

            return StreamingResponse(events(), media_type="text/event-stream")

        @app.post("/messages")
        async def legacy_messages(request: Request) -> Any:
            payload = await request.json()
            if "id" not in payload:
                return Response(status_code=202)
            queue = self.endpoint_queue
            if queue is None:
                return Response(status_code=409)
            method = payload.get("method")
            if method == "initialize":
                reply = {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "serverInfo": {"name": "fake-legacy", "version": "1"},
                    },
                }
            elif method == "tools/list":
                reply = _tools_list(payload)
            elif method == "tools/call":
                reply = _tool_result(payload)
            else:
                reply = {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "error": {"message": f"unknown {method}"},
                }
            await queue.put(_sse(reply))
            return Response(status_code=202)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def fake_server() -> Iterator[tuple[str, FakeServer]]:
    server = FakeServer()
    port = _free_port()
    config = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="warning")
    uv = uvicorn.Server(config)
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not uv.started and time.time() < deadline:
        time.sleep(0.05)
    if not uv.started:
        raise RuntimeError("假 MCP server 没起来")
    try:
        yield f"http://127.0.0.1:{port}", server
    finally:
        uv.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def server_url(fake_server: tuple[str, FakeServer]) -> str:
    base, server = fake_server
    # 每个用例从干净状态开始：握手状态与会话头是 server 侧的全局量
    server.initialized = False
    server.seen_headers.clear()
    server.endpoint_queue = None
    return base


# ---------- 传输推断 ----------


def test_transport_inference(mcp_module):
    Runtime = mcp_module.McpRuntime
    assert Runtime.transport_of(mcp_module.McpServerConfig(command="npx")) == "stdio"
    assert Runtime.transport_of(mcp_module.McpServerConfig(url="https://x/mcp")) == "http"
    # 旧式实现的约定：路径以 /sse 结尾
    assert Runtime.transport_of(mcp_module.McpServerConfig(url="https://x/sse")) == "sse"
    assert Runtime.transport_of(mcp_module.McpServerConfig(url="https://x/sse/")) == "sse"
    # 显式选择优先于推断
    assert (
        Runtime.transport_of(mcp_module.McpServerConfig(url="https://x/mcp", transport="sse"))
        == "sse"
    )
    assert (
        Runtime.transport_of(mcp_module.McpServerConfig(command="npx", transport="http")) == "http"
    )


def test_transport_validation(mcp_module):
    runtime = mcp_module.McpRuntime({})
    with pytest.raises(ValueError, match="transport 只能"):
        runtime.upsert("x", {"command": "npx", "transport": "carrier-pigeon"})
    with pytest.raises(ValueError, match="stdio 传输必须填 command"):
        runtime.upsert("x", {"transport": "stdio"})
    with pytest.raises(ValueError, match="必须填 url"):
        runtime.upsert("x", {"transport": "http"})
    with pytest.raises(ValueError, match="必须填 url"):
        runtime.upsert("x", {"transport": "sse"})
    with pytest.raises(ValueError, match="要么填 command"):
        runtime.upsert("x", {})
    with pytest.raises(ValueError, match="只接受 http/https"):
        runtime.upsert("x", {"url": "ftp://host/mcp", "transport": "http"})


# ---------- Streamable HTTP ----------


async def test_streamable_http_discover(server_url: str, mcp_module):
    """POST /mcp 走完握手 + tools/list，并把会话 id 与协议版本带上。"""
    base, server = server_url, mcp_module
    del base, server
    runtime = mcp_module.McpRuntime(
        {"remote": mcp_module.McpServerConfig(url=f"{server_url}/mcp", transport="http")}
    )
    tools = await runtime.discover_tools("remote")
    assert [tool.name for tool in tools] == ["search"]
    assert tools[0].parameters["properties"] == {"q": {"type": "string"}}


async def test_streamable_http_execute_with_sse_response(
    server_url: str, fake_server: tuple[str, FakeServer], mcp_module
):
    """POST 的响应是 SSE 流时也要能摘出 response（不是只认 JSON）。"""
    _, server = fake_server
    runtime = mcp_module.McpRuntime(
        {"remote": mcp_module.McpServerConfig(url=f"{server_url}/mcp", transport="http")}
    )
    result = await runtime.execute("mcp__remote__search", {"q": "x"}, context={})
    assert "ok:search" in json.dumps(result, ensure_ascii=False)
    # 会话 id 与协商版本必须回带：严格实现缺这两个头会 400
    assert server.seen_headers["mcp-session-id"] == SESSION_ID
    assert server.seen_headers["mcp-protocol-version"] == "2025-03-26"


async def test_streamable_http_sends_custom_headers(
    server_url: str, fake_server: tuple[str, FakeServer], mcp_module
):
    """注册表里的 headers（通常放 Authorization）要出现在请求上。"""
    _, server = fake_server
    runtime = mcp_module.McpRuntime(
        {
            "remote": mcp_module.McpServerConfig(
                url=f"{server_url}/mcp",
                transport="http",
                headers={"Authorization": "Bearer t0ken"},
            )
        }
    )
    await runtime.discover_tools("remote")
    assert server.seen_headers["authorization"] == "Bearer t0ken"


async def test_streamable_http_unreachable(mcp_module):
    """连不上要报可读错误，别把 httpx 的堆栈抛给界面。"""
    runtime = mcp_module.McpRuntime(
        {"remote": mcp_module.McpServerConfig(url="http://127.0.0.1:9/mcp", transport="http")}
    )
    with pytest.raises(RuntimeError, match="mcp_http_error"):
        await runtime.discover_tools("remote")


# ---------- 旧式 HTTP+SSE ----------


async def test_legacy_sse_discover(server_url: str, mcp_module):
    """GET 开流 → 读 endpoint 事件 → POST 到该地址 → 响应回到流上。"""
    runtime = mcp_module.McpRuntime(
        {"legacy": mcp_module.McpServerConfig(url=f"{server_url}/sse", transport="sse")}
    )
    tools = await runtime.discover_tools("legacy")
    assert [tool.name for tool in tools] == ["search"]


async def test_legacy_sse_execute(
    server_url: str, fake_server: tuple[str, FakeServer], mcp_module
):
    _, server = fake_server
    runtime = mcp_module.McpRuntime(
        {
            "legacy": mcp_module.McpServerConfig(
                url=f"{server_url}/sse",
                transport="sse",
                headers={"Authorization": "Bearer legacy"},
            )
        }
    )
    result = await runtime.execute("mcp__legacy__search", {"q": "x"}, context={})
    assert "ok:search" in json.dumps(result, ensure_ascii=False)
    assert server.seen_headers["authorization"] == "Bearer legacy"


async def test_legacy_sse_unreachable(mcp_module):
    runtime = mcp_module.McpRuntime(
        {"legacy": mcp_module.McpServerConfig(url="http://127.0.0.1:9/sse", transport="sse")}
    )
    with pytest.raises(RuntimeError, match="mcp_http_error"):
        await runtime.discover_tools("legacy")


# ---------- SSE 解析 ----------


def test_parse_sse_block(mcp_module):
    parser = mcp_module.parse_sse_block
    assert parser("event: endpoint\ndata: /messages") == ("endpoint", "/messages")
    assert parser("data: a\ndata: b") == ("message", "a\nb")
    # 只有注释/空行的事件要忽略，不能让调用方拿到空数据
    assert parser(": keep-alive") is None
    assert parser("event: ping") is None
    # 冒号后的单个空格是分隔符，多余空格属于数据
    assert parser("data:  spaced ") == ("message", " spaced ")

"""mcp.runtime：`upload_image_file` —— 原始字节走 POST /images，不经过模型 base64。

这条工具的存在理由：`mcp__<server>__upload_image(b64)` 的字节要由模型生成，
长 base64 会漂移；这里由 Portico 读工作区文件，只把短路径交给模型。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest


def _server(**extra):
    payload = {"url": "http://sim.test/mcp", "headers": {"Authorization": "Bearer t"}}
    payload.update(extra)
    return payload


def _runtime(mcp_module, handler, **kwargs):
    servers = {"riscv_sim": mcp_module.McpServerConfig.model_validate(_server())}
    return mcp_module.McpRuntime(
        servers,
        upload_server="riscv_sim",
        http_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ),
        **kwargs,
    )


def _workspace(tmp_path: Path) -> tuple[Path, bytes]:
    target = tmp_path / "output" / "image" / "osz.elf"
    target.parent.mkdir(parents=True)
    blob = b"\x7fELF" + bytes(range(64))
    target.write_bytes(blob)
    return tmp_path, blob


def test_upload_tool_only_when_http_server_exists(mcp_module):
    assert "upload_image_file" not in {
        spec.name for spec in mcp_module.McpRuntime({}).tools()
    }
    stdio = {"riscv_sim": mcp_module.McpServerConfig(command="python3", args=["x"])}
    assert "upload_image_file" not in {
        spec.name for spec in mcp_module.McpRuntime(stdio).tools()
    }
    servers = {"riscv_sim": mcp_module.McpServerConfig.model_validate(_server())}
    runtime = mcp_module.McpRuntime(servers)
    assert "upload_image_file" in {spec.name for spec in runtime.tools()}
    # resolve() 只解析 mcp__server__tool；不能因为多了一条非 MCP 工具就越界。
    assert runtime.resolve(["riscv_sim"], []) == []


async def test_upload_image_file_posts_raw_bytes_and_boots(tmp_path: Path, mcp_module):
    workspace, blob = _workspace(tmp_path)
    calls: list[tuple[str, bytes, dict[str, str]]] = []
    images = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal images
        calls.append(
            (request.url.path, request.content, dict(request.headers))
        )
        if request.url.path == "/mcp":
            body = json.loads(request.content)
            assert body["params"]["name"] == "boot"
            assert body["params"]["arguments"]["board"] == "qemu-virt"
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": "upload-boot", "result": {"ok": True}},
            )
        if request.url.path == "/images":
            images += 1
            if images == 1:
                return httpx.Response(
                    409,
                    json={
                        "ok": False,
                        "code": "E_MCP-02",
                        "detail": "这个客户端还没有会话：先调 boot",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "session_id": "sess-1",
                    "bytes": len(request.content),
                    "kind": "Elf",
                    "entry": 0x80000000,
                    "segments": [{"base": 0x80000000, "size": len(request.content)}],
                },
            )
        return httpx.Response(404)

    runtime = _runtime(mcp_module, handler)
    result = await runtime.execute(
        "upload_image_file",
        {"path": "output/image/osz.elf"},
        context={"workspace": str(workspace), "session_id": "s1"},
    )

    assert "已上传 osz.elf" in result.value
    assert f"{len(blob)} B" in result.value
    assert "Elf" in result.value
    assert result.meta["upload"]["bytes"] == len(blob)
    # 第一次 /images 409 → /mcp boot → 第二次 /images 200
    paths = [path for path, _, _ in calls]
    assert paths == ["/images", "/mcp", "/images"]
    image_calls = [content for path, content, _ in calls if path == "/images"]
    assert image_calls == [blob, blob]
    headers = [headers for path, _, headers in calls if path == "/images"][-1]
    assert headers["x-image-name"] == "osz.elf"
    assert headers["content-type"] == "application/octet-stream"
    assert headers["authorization"] == "Bearer t"


async def test_upload_image_file_rejects_path_outside_workspace(
    tmp_path: Path, mcp_module
):
    runtime = _runtime(mcp_module, lambda request: httpx.Response(500))
    with pytest.raises(ValueError, match="越出工作区"):
        await runtime.execute(
            "upload_image_file",
            {"path": "../secret.elf"},
            context={"workspace": str(tmp_path), "session_id": "s1"},
        )


async def test_upload_image_file_rejects_sensitive_file(tmp_path: Path, mcp_module):
    target = tmp_path / ".env.elf"
    target.write_bytes(b"\x7fELF")
    runtime = _runtime(mcp_module, lambda request: httpx.Response(500))
    with pytest.raises(ValueError, match="敏感文件"):
        await runtime.execute(
            "upload_image_file",
            {"path": ".env.elf"},
            context={"workspace": str(tmp_path), "session_id": "s1"},
        )


async def test_upload_image_file_rejects_bad_name(tmp_path: Path, mcp_module):
    _workspace(tmp_path)
    runtime = _runtime(mcp_module, lambda request: httpx.Response(500))
    with pytest.raises(ValueError, match="\\.elf 或 \\.bin"):
        await runtime.execute(
            "upload_image_file",
            {"path": "output/image/osz.elf", "name": "osz.txt"},
            context={"workspace": str(tmp_path), "session_id": "s1"},
        )


async def test_upload_image_file_surfaces_http_error(tmp_path: Path, mcp_module):
    workspace, _ = _workspace(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401, json={"ok": False, "code": "E_MCP-08", "detail": "unauthorized"}
        )

    runtime = _runtime(mcp_module, handler)
    with pytest.raises(ValueError, match="upload_http_401"):
        await runtime.execute(
            "upload_image_file",
            {"path": "output/image/osz.elf"},
            context={"workspace": str(workspace), "session_id": "s1"},
        )

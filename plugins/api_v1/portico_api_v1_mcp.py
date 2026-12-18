"""api.v1 的 MCP 设置路由：server 注册表读写 + 工具发现。

挂到 api.v1 的同一个 router 上（沿用其错误格式与鉴权依赖）。
语义见 `docs/design/zportico-with-graph.html` §7.4：MCP 是「声明式资产」，
注册表是 `<data_dir>/mcp_servers.json`，改完由 mcp.runtime 插件重载生效。

这里只通过能力接口说话（`mcp_runtime` 的 describe/upsert/remove/discover_tools），
不 import 插件模块本身——插件是可停用的，依赖它的 Python 符号会把 api.v1 一起拖死。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

from portico.kernel.errors import InvalidRequest, NotFound
from portico.kernel.graph import MCP_RUNTIME_CAPABILITY
from portico.kernel.tooling import TOOL_RUNTIME_CAPABILITY

PLUGIN_ID = "mcp.runtime"


def _service(runtime: Any) -> Any:
    service = runtime.capabilities.get(MCP_RUNTIME_CAPABILITY)
    if service is None:
        raise NotFound("mcp.runtime 插件未启用")
    return service


def _tool_count(runtime: Any) -> int:
    """注册表里的工具到底有没有进工具表（插件停用/没重载时为 0）。"""
    provider = runtime.capabilities.get(TOOL_RUNTIME_CAPABILITY)
    if provider is None:
        return 0
    try:
        return sum(1 for spec in provider.list_tools() if spec.name.startswith("mcp__"))
    except Exception:  # noqa: BLE001 - 工具表问题不该让设置页打不开
        return 0


def _payload(service: Any, name: str) -> dict[str, Any]:
    for item in service.describe():
        if item["name"] == name:
            return item
    raise NotFound(f"未知 MCP server：{name}")


async def _reload(runtime: Any) -> dict[str, Any]:
    """重载 mcp.runtime 让工具与提示词同步；失败只报告，不回滚已写文件。

    工具提示词在 setup 里注册成 system prompt section，而 section 注册是一次性的，
    所以改完注册表必须让插件重新 setup 一遍才能刷新。
    """
    try:
        await runtime.reload_plugin(PLUGIN_ID)
    except Exception as exc:  # noqa: BLE001 - 写盘已成功，生效失败要如实报告
        return {"reloaded": [], "skipped": [f"{PLUGIN_ID}：{exc}"]}
    return {"reloaded": [PLUGIN_ID], "skipped": []}


def register_mcp_routes(router: APIRouter, *, runtime: Any, require_local_origin: Any) -> None:
    """把 MCP 设置端点注册到 api.v1 的 router。"""

    @router.get("/settings/mcp", summary="MCP server 注册表（env 值不回显）")
    async def list_mcp_servers() -> dict[str, Any]:
        service = runtime.capabilities.get(MCP_RUNTIME_CAPABILITY)
        if service is None:
            return {"items": [], "available": False, "registry_path": "", "tool_count": 0}
        return {
            "items": service.describe(),
            "available": True,
            "registry_path": service.registry_path,
            "tool_count": _tool_count(runtime),
        }

    @router.put("/settings/mcp/{name}", summary="新增 / 修改一个 MCP server")
    async def put_mcp_server(request: Request, name: str, body: dict[str, Any]) -> dict[str, Any]:
        require_local_origin(request)
        service = _service(runtime)
        server = body.get("server") if isinstance(body, dict) else None
        if not isinstance(server, dict):
            raise InvalidRequest('请求体需要 {"server": {...}}')
        try:
            service.upsert(name, server)
        except ValueError as exc:  # schema / 命名 / 上限校验都走这里
            raise InvalidRequest(str(exc)) from exc
        applied = await _reload(runtime)
        current = runtime.capabilities.get(MCP_RUNTIME_CAPABILITY)
        return {
            "server": _payload(current, name),
            "write": {"path": current.registry_path},
            "applied": applied,
        }

    @router.delete("/settings/mcp/{name}", summary="删除一个 MCP server")
    async def delete_mcp_server(request: Request, name: str) -> dict[str, Any]:
        require_local_origin(request)
        service = _service(runtime)
        try:
            service.remove(name)
        except KeyError as exc:
            raise NotFound(f"未知 MCP server：{name}") from exc
        applied = await _reload(runtime)
        return {"name": name, "deleted": True, "applied": applied}

    @router.post(
        "/settings/mcp/{name}/discover",
        summary="连上 server 拉取 tools/list 并写回注册表",
    )
    async def discover_mcp_tools(
        request: Request,
        name: str,
        save: bool = Query(default=True, description="是否把结果写回注册表"),
    ) -> dict[str, Any]:
        require_local_origin(request)
        service = _service(runtime)
        try:
            tools = await service.discover_tools(name)
        except KeyError as exc:
            raise NotFound(f"未知 MCP server：{name}") from exc
        except Exception as exc:  # noqa: BLE001 - 连不上/握手失败都回灌给界面
            raise InvalidRequest(f"拉取工具失败：{exc}") from exc
        if save:
            current = runtime.capabilities.get(MCP_RUNTIME_CAPABILITY)
            if current is not None:
                current.save_tools(name, tools)
                await _reload(runtime)
        return {
            "name": name,
            "tools": [tool.model_dump() for tool in tools],
            "saved": save,
        }

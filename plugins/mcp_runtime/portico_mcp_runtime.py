"""mcp.runtime：MCP server 注册表 + 工具发现/执行（P1，stdio JSON-RPC）。

语义基准：`docs/design/zportico-with-graph.html` §7.4。
- 注册表：`mcp_servers.json`，`{server: {command,args,env,url,timeout_ms,tools:[...]}}`。
- 工具名：`mcp__<server>__<tool>`，可被节点 `mcp: {servers, allow}` 白名单引用。
- 执行：stdio server 走 JSON-RPC `tools/call`（一次调用一进程，超时 kill）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from portico.kernel.graph.capabilities import MCP_RUNTIME_CAPABILITY
from portico.kernel.tooling import TOOL_PROVIDER_CAPABILITY, ToolSpec
from portico.sdk import PluginBase

LOGGER = logging.getLogger("portico.plugin.mcp.runtime")

PLUGIN_ID = "mcp.runtime"


class McpToolDecl(BaseModel):
    """server 声明的工具（用于生成 ToolSpec）。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    parameters: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    #: 第三方 MCP 工具自己的提示词；为空时 registry 使用 generic fallback。
    prompt: str = ""


class McpServerConfig(BaseModel):
    """一个 MCP server 的配置。"""

    model_config = ConfigDict(extra="forbid")

    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    timeout_ms: int = 30_000
    tools: list[McpToolDecl] = Field(default_factory=list)
    #: 可选：server 级工具提示词（按工具短名），tool.prompt 优先。
    tool_prompts: dict[str, str] = Field(default_factory=dict)


class McpRuntime:
    """`mcp_runtime` + `tool_provider` 能力实现。"""

    plugin_id = PLUGIN_ID

    def __init__(self, servers: dict[str, McpServerConfig]) -> None:
        self._servers = servers

    # ---- 目录 ----

    def names(self) -> list[str]:
        return sorted(self._servers)

    def tools(self) -> list[ToolSpec]:
        specs: list[ToolSpec] = []
        for server_name, server in self._servers.items():
            for tool in server.tools:
                specs.append(
                    ToolSpec(
                        name=f"mcp__{server_name}__{tool.name}",
                        description=tool.description,
                        parameters=tool.parameters,
                        requires_approval=False,
                        timeout_s=max(0.1, server.timeout_ms / 1000),
                        provider=PLUGIN_ID,
                    )
                )
        return specs

    def resolve(self, servers: list[str], allow: list[str]) -> list[ToolSpec]:
        """按节点 `mcp: {servers, allow}` 解析可用工具（allow 为空 = 该 server 全部）。"""
        wanted = set(servers)
        specs = [spec for spec in self.tools() if spec.name.split("__")[1] in wanted]
        if allow:
            allowed = set(allow)
            specs = [spec for spec in specs if spec.name in allowed]
        return specs

    # ---- 执行 ----

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        del context
        parts = name.split("__")
        if len(parts) != 3:
            raise KeyError(f"非法 MCP 工具名：{name}")
        _, server_name, tool_name = parts
        server = self._servers.get(server_name)
        if server is None:
            raise KeyError(f"未知 MCP server：{server_name}")
        if not server.command:
            raise RuntimeError("mcp_unsupported：仅支持 stdio server（command）")
        return await self._call_stdio(server, tool_name, arguments)

    async def _call_stdio(
        self, server: McpServerConfig, tool_name: str, arguments: dict[str, Any]
    ) -> Any:
        env = {**os.environ, **server.env}
        process = await asyncio.create_subprocess_exec(
            server.command,
            *server.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        request = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            }
        )
        try:
            stdout, _stderr = await asyncio.wait_for(
                process.communicate((request + "\n").encode("utf-8")),
                timeout=server.timeout_ms / 1000,
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            raise RuntimeError("mcp_timeout") from None
        lines = stdout.decode("utf-8", "replace").strip().splitlines()
        payload = json.loads(lines[-1]) if lines else {}
        if "error" in payload:
            raise RuntimeError(str(payload["error"]))
        return payload.get("result")


def load_registry(path: Path) -> dict[str, McpServerConfig]:
    """读取 `mcp_servers.json`；文件缺失返回空目录。"""
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {name: McpServerConfig.model_validate(spec) for name, spec in data.items()}


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: 注册表路径；留空取 `<data_dir>/mcp_servers.json`。
    registry_path: str = ""


class Plugin(PluginBase):
    config_model = Config

    def __init__(self) -> None:
        self._runtime: McpRuntime | None = None

    async def setup(self, ctx: Any) -> None:
        path = (
            Path(ctx.config.registry_path).expanduser()
            if ctx.config.registry_path
            else Path(ctx.data_dir) / "mcp_servers.json"
        )
        try:
            servers = load_registry(path)
        except Exception as exc:  # noqa: BLE001 - 注册表坏不拖垮插件启动
            LOGGER.warning("MCP 注册表加载失败 %s：%s", path, exc)
            servers = {}
        runtime = McpRuntime(servers)
        self._runtime = runtime
        ctx.capabilities.provide(MCP_RUNTIME_CAPABILITY, runtime, priority=10)
        ctx.capabilities.provide(TOOL_PROVIDER_CAPABILITY, runtime, priority=20)
        # 第三方 MCP 工具自注册 guidance；没写 prompt 的走 registry generic。
        registry = getattr(ctx, "system_prompt", None)
        if registry is not None:
            index = 0
            for server_name, server in servers.items():
                for tool in server.tools:
                    text = tool.prompt or server.tool_prompts.get(tool.name, "")
                    if not text.strip():
                        continue
                    index += 1
                    try:
                        registry.section(
                            name=f"tool:mcp__{server_name}__{tool.name}",
                            order=2000 + index,
                            text=text,
                            source=ctx.plugin_id,
                        )
                    except ValueError:
                        pass

    async def teardown(self) -> None:
        self._runtime = None


__all__ = ["Config", "McpRuntime", "McpServerConfig", "Plugin", "load_registry"]

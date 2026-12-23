"""mcp.runtime：MCP server 注册表 + 工具发现/执行（stdio JSON-RPC）。

语义基准：`docs/design/zportico-with-graph.html` §7.4。
- 注册表：`mcp_servers.json`，`{server: {command,args,env,url,timeout_ms,tools:[...]}}`。
- 工具名：`mcp__<server>__<tool>`，可被节点 `mcp: {servers, allow}` 白名单引用。
- 执行：stdio server 先 `initialize` 握手，再 `tools/call`（一次调用一进程，超时 kill）。
- 发现：`tools/list` 拉取 server 真实声明的工具，回写注册表，免得手抄 schema。

注册表由设置页维护（`GET/PUT/DELETE /api/v1/settings/mcp*`），改动只落在
`mcp_servers.json` 这一个文件，不写 `portico.yaml`——server 数量多、变化快。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from portico_mcp_transports import (
    _HttpSession,
    _Session,
    _SseSession,
    _StdioSession,
)
from pydantic import BaseModel, ConfigDict, Field

from portico.kernel.graph.capabilities import MCP_RUNTIME_CAPABILITY
from portico.kernel.tooling import TOOL_PROVIDER_CAPABILITY, ToolSpec
from portico.sdk import PluginBase

LOGGER = logging.getLogger("portico.plugin.mcp.runtime")

PLUGIN_ID = "mcp.runtime"

#: server 名与图节点 `mcp.servers` 用的是同一套规则（见 kernel/graph/loader.py）。
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

#: 与 kernel/graph/loader.py 对齐的上限，超了拒绝。
MAX_SERVERS = 16

#: 更新注册表时，env/headers 的值写成这个占位符表示「沿用已保存的值」（界面不回显密钥）。
KEEP_SECRET = "***"

#: 传输方式：auto 按 command/url 推断。
TRANSPORTS = ("auto", "stdio", "http", "sse")


def _merge_secrets(incoming: dict[str, str], previous: dict[str, str]) -> dict[str, str]:
    """处理「`***` 表示沿用旧值」：不认识的占位符直接丢掉，避免写进注册表。

    界面上密钥显示为 `***`，用户不改就原样提交回来；这里把它换回已保存的值。
    旧值也没有时（首次保存就填了 `***`）丢掉这一项，不要存一个字面量 `***`。
    """
    merged: dict[str, str] = {}
    for key, value in incoming.items():
        if value == KEEP_SECRET:
            saved = previous.get(key)
            if saved:
                merged[key] = saved
            continue
        if value:
            merged[key] = value
    return merged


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
    #: 传输方式：auto（按 command/url 推断）| stdio | http（Streamable HTTP）| sse（旧式 HTTP+SSE）。
    transport: str = "auto"
    #: 远程 server 的附加请求头（通常放 Authorization）；值不回显，写 `***` 表示沿用旧值。
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_ms: int = 30_000
    tools: list[McpToolDecl] = Field(default_factory=list)
    #: 可选：server 级工具提示词（按工具短名），tool.prompt 优先。
    tool_prompts: dict[str, str] = Field(default_factory=dict)


class McpRuntime:
    """`mcp_runtime` + `tool_provider` 能力实现。"""

    plugin_id = PLUGIN_ID

    def __init__(self, servers: dict[str, McpServerConfig], *, registry_path: Path | None = None) -> None:
        self._servers = dict(servers)
        self._registry_path = registry_path

    # ---- 目录 ----

    def names(self) -> list[str]:
        return sorted(self._servers)

    @property
    def registry_path(self) -> str:
        """注册表文件路径（设置页提示「改的是哪个文件」）；空 = 只读内存。"""
        return str(self._registry_path) if self._registry_path else ""

    def servers(self) -> dict[str, McpServerConfig]:
        """当前注册表（只读视图，调用方不要原地改）。"""
        return dict(self._servers)

    def describe(self, *, mask_secrets: bool = True) -> list[dict[str, Any]]:
        """给界面看的清单：env 只给键名，值不回显。"""
        items: list[dict[str, Any]] = []
        for name in self.names():
            server = self._servers[name]
            items.append(
                {
                    "name": name,
                    "command": server.command or "",
                    "args": list(server.args),
                    "env": {key: (KEEP_SECRET if mask_secrets else value) for key, value in server.env.items()},
                    "url": server.url or "",
                    "transport": server.transport or "auto",
                    "headers": {
                        key: (KEEP_SECRET if mask_secrets else value)
                        for key, value in server.headers.items()
                    },
                    "timeout_ms": server.timeout_ms,
                    "tools": [tool.model_dump() for tool in server.tools],
                    "tool_prompts": dict(server.tool_prompts),
                }
            )
        return items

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
        # 按名排序：注册表顺序会随编辑变动，稳定顺序让提示词 diff 安静。
        return sorted(specs, key=lambda spec: spec.name)

    def resolve(self, servers: list[str], allow: list[str]) -> list[ToolSpec]:
        """按节点 `mcp: {servers, allow}` 解析可用工具（allow 为空 = 该 server 全部）。"""
        wanted = set(servers)
        specs = [spec for spec in self.tools() if spec.name.split("__")[1] in wanted]
        if allow:
            allowed = set(allow)
            specs = [spec for spec in specs if spec.name in allowed]
        return specs

    # ---- 注册表维护（设置页） ----

    def upsert(self, name: str, spec: McpServerConfig | dict[str, Any]) -> McpServerConfig:
        """新增或替换一个 server，并立刻落盘。`env` 里的 `***` 沿用旧值。

        接受 dict 是为了让 api.v1 不必 import 本插件的模型：调用方给原始
        JSON，schema 校验、密钥沿用、上限检查都在这里一次做完。
        """
        if not NAME_RE.match(name):
            raise ValueError(f"server 名非法：{name}（小写字母/数字/-/_，≤64 字符）")
        if name not in self._servers and len(self._servers) >= MAX_SERVERS:
            raise ValueError(f"MCP server 最多 {MAX_SERVERS} 个")
        incoming = McpServerConfig.model_validate(spec) if isinstance(spec, dict) else spec
        self._validate_transport(incoming)
        previous = self._servers.get(name)
        merged = incoming.model_copy(deep=True)
        if previous is not None:
            # env 与 headers 都可能存密钥：`***` 表示沿用旧值，空值等于删掉这一项。
            merged.env = _merge_secrets(merged.env, previous.env)
            merged.headers = _merge_secrets(merged.headers, previous.headers)
        else:
            merged.env = _merge_secrets(merged.env, {})
            merged.headers = _merge_secrets(merged.headers, {})
        self._servers[name] = merged
        self._persist()
        return merged

    @staticmethod
    def _validate_transport(server: McpServerConfig) -> None:
        """保存时就检查传输方式与配置是否自洽，别等到调用工具才报错。"""
        value = (server.transport or "auto").strip().lower()
        if value not in TRANSPORTS:
            raise ValueError(
                f"transport 只能是 {'/'.join(TRANSPORTS)}，收到 {server.transport!r}"
            )
        if value == "stdio" and not server.command:
            raise ValueError("stdio 传输必须填 command")
        if value in ("http", "sse") and not (server.url or "").strip():
            raise ValueError(f"{value} 传输必须填 url")
        if value == "auto":
            if not server.command and not (server.url or "").strip():
                raise ValueError("要么填 command（本地 stdio server），要么填 url（远程 server）")
            return
        if server.url:
            scheme = server.url.split(":", 1)[0].lower()
            if scheme not in ("http", "https"):
                raise ValueError(f"url 只接受 http/https，收到 {scheme!r}")

    def remove(self, name: str) -> None:
        if name not in self._servers:
            raise KeyError(f"未知 MCP server：{name}")
        del self._servers[name]
        self._persist()

    def _persist(self) -> None:
        if self._registry_path is None:
            return
        save_registry(self._registry_path, self._servers)

    # ---- 发现 ----

    async def discover_tools(self, name: str) -> list[McpToolDecl]:
        """连上 server 握手后 `tools/list`，返回它真正声明的工具。"""
        server = self._servers.get(name)
        if server is None:
            raise KeyError(f"未知 MCP server：{name}")
        session = await self._open(server)
        try:
            await session.initialize()
            response = await session.request("tools/list", {})
        finally:
            await session.close()
        raw = (response.get("result") or {}).get("tools") or []
        declared: list[McpToolDecl] = []
        for tool in raw:
            if not isinstance(tool, dict):
                continue
            tool_name = str(tool.get("name") or "").strip()
            if not tool_name:
                continue
            schema = tool.get("inputSchema") or tool.get("parameters")
            if not isinstance(schema, dict) or not schema:
                schema = {"type": "object", "properties": {}}
            declared.append(
                McpToolDecl(
                    name=tool_name,
                    description=str(tool.get("description") or ""),
                    parameters=schema,
                )
            )
        return declared

    def save_tools(self, name: str, tools: list[McpToolDecl | dict[str, Any]]) -> McpServerConfig:
        """把发现到的工具写回注册表（保留已有 prompt）。"""
        server = self._servers.get(name)
        if server is None:
            raise KeyError(f"未知 MCP server：{name}")
        declared = [
            McpToolDecl.model_validate(tool) if isinstance(tool, dict) else tool for tool in tools
        ]
        prompts = {tool.name: tool.prompt for tool in server.tools if tool.prompt}
        updated = server.model_copy(deep=True)
        updated.tools = [
            tool.model_copy(update={"prompt": prompts.get(tool.name, "")}) for tool in declared
        ]
        self._servers[name] = updated
        self._persist()
        return updated

    # ---- 执行 ----

    async def _open(self, server: McpServerConfig) -> _Session:
        """按配置打开一个会话；传输方式由 `transport` 决定（auto 时看 url/command）。"""
        transport = self.transport_of(server)
        if transport == "stdio":
            if not server.command:
                raise RuntimeError("mcp_config_error：stdio 传输需要填 command")
            env = {**os.environ, **{k: v for k, v in server.env.items() if v}}
            try:
                process = await asyncio.create_subprocess_exec(
                    server.command,
                    *server.args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
            except FileNotFoundError as exc:
                raise RuntimeError(
                    f"mcp_command_missing：找不到命令 {server.command}（没装或不在 PATH 里）"
                ) from exc
            return _StdioSession(process, timeout_ms=server.timeout_ms)
        url = (server.url or "").strip()
        if not url:
            raise RuntimeError(f"mcp_config_error：{transport} 传输需要填 url")
        headers = {k: v for k, v in server.headers.items() if v and v != KEEP_SECRET}
        if transport == "sse":
            return _SseSession(url, headers=headers, timeout_ms=server.timeout_ms)
        return _HttpSession(url, headers=headers, timeout_ms=server.timeout_ms)

    @staticmethod
    def transport_of(server: McpServerConfig) -> str:
        """决定这个 server 走哪条传输。

        `auto` 的推断顺序：有 command 就是 stdio（本地 server 的常规形态）；
        只给 url 时，路径以 `/sse` 结尾的按旧式 HTTP+SSE 处理（这是旧式实现的
        事实约定，Atlassian/Linear 等托管服务都用它），其余按 Streamable HTTP。
        推断错了可以在界面上显式选。
        """
        value = (server.transport or "auto").strip().lower()
        if value in ("stdio", "http", "sse"):
            return value
        if server.command:
            return "stdio"
        if server.url:
            return "sse" if server.url.rstrip("/").endswith("/sse") else "http"
        return "stdio"

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        del context
        parts = name.split("__")
        if len(parts) != 3:
            raise KeyError(f"非法 MCP 工具名：{name}")
        _, server_name, tool_name = parts
        server = self._servers.get(server_name)
        if server is None:
            raise KeyError(f"未知 MCP server：{server_name}")
        session = await self._open(server)
        try:
            await session.initialize()
            payload = await session.request(
                "tools/call", {"name": tool_name, "arguments": arguments}
            )
        except TimeoutError:
            raise RuntimeError("mcp_timeout") from None
        finally:
            await session.close()
        return payload.get("result")


def load_registry(path: Path) -> dict[str, McpServerConfig]:
    """读取 `mcp_servers.json`；文件缺失返回空目录。"""
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"MCP 注册表顶层必须是对象：{path}")
    return {name: McpServerConfig.model_validate(spec) for name, spec in data.items()}


def save_registry(path: Path, servers: dict[str, McpServerConfig]) -> None:
    """原子写回 `mcp_servers.json`（先写临时文件再 rename）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        name: server.model_dump(exclude_defaults=True) for name, server in sorted(servers.items())
    }
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        temp.chmod(0o600)
    except OSError:  # noqa: BLE001 - 某些文件系统不支持 chmod
        pass
    temp.replace(path)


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
        runtime = McpRuntime(servers, registry_path=path)
        self._runtime = runtime
        ctx.capabilities.provide(MCP_RUNTIME_CAPABILITY, runtime, priority=10)
        ctx.capabilities.provide(TOOL_PROVIDER_CAPABILITY, runtime, priority=20)
        # 第三方 MCP 工具自注册 guidance；没写 prompt 的工具只靠 ToolDef.description。
        # 停用/重载时 PluginManager 会按来源摘掉这些 section，所以重载后能反映新注册表。
        registry = getattr(ctx, "system_prompt", None)
        if registry is not None:
            index = 0
            for server_name, server in servers.items():
                for tool in server.tools:
                    text = tool.prompt or server.tool_prompts.get(tool.name, "")
                    if not text.strip():
                        continue
                    index += 1
                    registry.section(
                        name=f"tool:mcp__{server_name}__{tool.name}",
                        order=2000 + index,
                        text=text,
                        source=ctx.plugin_id,
                    )

    async def teardown(self) -> None:
        self._runtime = None


__all__ = [
    "KEEP_SECRET",
    "Config",
    "McpRuntime",
    "McpServerConfig",
    "McpToolDecl",
    "Plugin",
    "load_registry",
    "save_registry",
]

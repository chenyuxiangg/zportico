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
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from portico_mcp_transports import (
    _HttpSession,
    _Session,
    _SseSession,
    _StdioSession,
)
from pydantic import BaseModel, ConfigDict, Field

from portico.kernel.access import ACCESS_CONTROL_CAPABILITY
from portico.kernel.fs import is_sensitive_path
from portico.kernel.graph.capabilities import MCP_RUNTIME_CAPABILITY
from portico.kernel.tooling import TOOL_PROVIDER_CAPABILITY, ToolResult, ToolSpec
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

#: 原始字节上传工具：把工作区文件直接 POST 到 MCP server 的 `/images`，
#: 不让 base64 经过模型上下文。和 `mcp__<server>__upload_image(b64)` 的区别
#: 只在字节怎么到 server：这里由 Portico 读文件，模型只给一个路径。
UPLOAD_TOOL = "upload_image_file"

#: 默认上传到哪个 MCP server；server 不存在或没有 url 时不注册这个工具。
DEFAULT_UPLOAD_SERVER = "riscv_sim"

#: 默认上传端点；server.url 以 `/mcp`、`/sse` 结尾时替换掉最后一段。
DEFAULT_UPLOAD_PATH = "/images"

#: 与 rsim MCP 的 `MAX_UPLOAD` 对齐；实际以服务端为准，这里只是提前挡住。
DEFAULT_UPLOAD_MAX_BYTES = 16 * 1024 * 1024

#: 上传是原始字节，超时给得比普通工具宽松。
DEFAULT_UPLOAD_TIMEOUT_S = 120.0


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

    def __init__(
        self,
        servers: dict[str, McpServerConfig],
        *,
        registry_path: Path | None = None,
        upload_server: str = DEFAULT_UPLOAD_SERVER,
        upload_path: str = DEFAULT_UPLOAD_PATH,
        upload_max_bytes: int = DEFAULT_UPLOAD_MAX_BYTES,
        upload_timeout_s: float = DEFAULT_UPLOAD_TIMEOUT_S,
        access: Callable[[], Any] | None = None,
        http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self._servers = dict(servers)
        self._registry_path = registry_path
        self._upload_server = upload_server
        self._upload_path = "/" + upload_path.strip("/")
        self._upload_max_bytes = max(0, int(upload_max_bytes))
        self._upload_timeout_s = max(1.0, float(upload_timeout_s))
        self._access = access
        self._http_client_factory = http_client_factory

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
        if self._upload_target() is not None:
            specs.append(self._upload_tool_spec())
        # 按名排序：注册表顺序会随编辑变动，稳定顺序让提示词 diff 安静。
        return sorted(specs, key=lambda spec: spec.name)

    def resolve(self, servers: list[str], allow: list[str]) -> list[ToolSpec]:
        """按节点 `mcp: {servers, allow}` 解析可用工具（allow 为空 = 该 server 全部）。"""
        wanted = set(servers)
        specs = []
        for spec in self.tools():
            parts = spec.name.split("__")
            if len(parts) == 3 and parts[0] == "mcp" and parts[1] in wanted:
                specs.append(spec)
        if allow:
            allowed = set(allow)
            specs = [spec for spec in specs if spec.name in allowed]
        return specs

    # ---- 原始字节上传（POST /images，不经过模型 base64） ----

    def _upload_target(self) -> tuple[str, McpServerConfig] | None:
        """配置的上传 server 是否存在且是 HTTP/SSE（必须有 url）。"""
        if not self._upload_server:
            return None
        server = self._servers.get(self._upload_server)
        if server is None or not (server.url or "").strip():
            return None
        return self._upload_server, server

    def _upload_tool_spec(self) -> ToolSpec:
        return ToolSpec(
            name=UPLOAD_TOOL,
            description=(
                "Upload a workspace file as raw bytes to the configured MCP server's "
                f"`{self._upload_path}` endpoint (same as POST /images; no base64 in the "
                "model context). Use this for ELF/bin firmware instead of "
                "`mcp__..._upload_image(b64)`. `path` is relative to the session "
                "workspace; the sim is booted automatically if it has no session."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "workspace-relative file path，例如 output/image/osz.elf",
                    },
                    "name": {
                        "type": "string",
                        "description": "镜像名（默认取文件名）；.elf=ELF，.bin=RawHex",
                    },
                    "board": {
                        "type": "string",
                        "description": "自动 boot 时的板模板，默认 qemu-virt",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            requires_approval=False,
            timeout_s=self._upload_timeout_s + 10.0,
            provider=PLUGIN_ID,
        )

    def _upload_url(self, server: McpServerConfig) -> str:
        """把 `.../mcp` 或 `.../sse` 换成上传端点；没有已知后缀就拼在 base 后面。"""
        parts = urlsplit((server.url or "").strip())
        path = parts.path.rstrip("/")
        for suffix in ("/mcp", "/sse"):
            if path.endswith(suffix):
                path = path[: -len(suffix)]
                break
        path = (path + self._upload_path) if path else self._upload_path
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))

    @staticmethod
    def _server_headers(server: McpServerConfig) -> dict[str, str]:
        return {
            key: value
            for key, value in server.headers.items()
            if value and value != KEEP_SECRET
        }

    def _new_http_client(self) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory()
        return httpx.AsyncClient(timeout=self._upload_timeout_s, follow_redirects=False)

    async def _boot_upload_target(
        self, client: httpx.AsyncClient, server: McpServerConfig, board: str
    ) -> None:
        headers = {
            **self._server_headers(server),
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
        }
        payload = {
            "jsonrpc": "2.0",
            "id": "upload-boot",
            "method": "tools/call",
            "params": {"name": "boot", "arguments": {"board": board}},
        }
        response = await client.post(server.url or "", headers=headers, json=payload)
        if response.status_code >= 400:
            raise ValueError(
                f"[upload_boot_{response.status_code}] 会话不存在，自动 boot 失败："
                f"{response.text[:300]}"
            )

    async def _post_upload(
        self,
        client: httpx.AsyncClient,
        server: McpServerConfig,
        blob: bytes,
        name: str,
    ) -> httpx.Response:
        headers = {
            **self._server_headers(server),
            "content-type": "application/octet-stream",
            "x-image-name": name,
        }
        return await client.post(self._upload_url(server), headers=headers, content=blob)

    @staticmethod
    def _upload_payload(response: httpx.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code >= 400:
            code = ""
            detail = ""
            if isinstance(payload, dict):
                code = str(payload.get("code") or "")
                detail = str(payload.get("detail") or "")
            if not detail:
                detail = response.text[:300]
            suffix = f" {code}:" if code else ""
            raise ValueError(
                f"[upload_http_{response.status_code}]{suffix} {detail}".rstrip()
            )
        if not isinstance(payload, dict):
            raise ValueError("[upload_bad_response] 上传接口没有返回 JSON")
        if payload.get("ok") is False:
            code = str(payload.get("code") or "upload_failed")
            detail = str(payload.get("detail") or "")
            raise ValueError(f"[{code}] {detail}".rstrip())
        return payload

    def _resolve_upload_file(
        self, arguments: dict[str, Any], context: Any
    ) -> tuple[bytes, str, str]:
        ctx = context or {}
        workspace = str(ctx.get("workspace") or "").strip()
        if not workspace:
            raise ValueError("[upload_no_workspace] upload_image_file 需要会话工作区")
        root = Path(workspace).resolve()
        raw = str(arguments.get("path") or "").strip()
        if not raw:
            raise ValueError("[upload_path_invalid] path 不能为空")
        target = (root / raw).resolve()
        if target != root and root not in target.parents:
            raise ValueError("[upload_path_invalid] path 越出工作区")
        if not target.is_file():
            raise ValueError(f"[upload_path_invalid] 不是工作区文件：{raw}")
        rel = target.relative_to(root)
        if is_sensitive_path(rel):
            raise ValueError("[upload_path_invalid] 不能上传敏感文件")
        access = self._access() if self._access is not None else None
        session_id = str(ctx.get("session_id") or "")
        if access is not None and session_id:
            try:
                decision = access.check_path(
                    session_id, target, "read", workspace=workspace
                )
            except Exception as exc:  # noqa: BLE001 - 授权失败 fail-closed
                raise ValueError(f"[permission_denied] 授权服务不可用：{exc}") from exc
            if not decision.allowed:
                raise ValueError(f"[permission_denied] {decision.reason}")
        name = str(arguments.get("name") or target.name).strip() or target.name
        if name != Path(name).name or "\r" in name or "\n" in name:
            raise ValueError("[upload_name_invalid] name 只能是文件名")
        if not name.lower().endswith((".elf", ".bin")):
            raise ValueError("[upload_name_invalid] name 必须以 .elf 或 .bin 结尾")
        size = target.stat().st_size
        if size <= 0:
            raise ValueError("[upload_empty] 文件为空")
        if self._upload_max_bytes and size > self._upload_max_bytes:
            raise ValueError(
                f"[upload_too_large] 文件 {size} B 超过上限 {self._upload_max_bytes} B"
            )
        blob = target.read_bytes()
        if self._upload_max_bytes and len(blob) > self._upload_max_bytes:
            raise ValueError(
                f"[upload_too_large] 文件 {len(blob)} B 超过上限 {self._upload_max_bytes} B"
            )
        return blob, str(rel), name

    async def _upload_image_file(
        self, arguments: dict[str, Any], *, context: Any = None
    ) -> ToolResult:
        target = self._upload_target()
        if target is None:
            raise ValueError(
                "[upload_unavailable] 没有可用的上传 server："
                f"{self._upload_server or '(未配置)'}"
            )
        server_name, server = target
        blob, rel, name = self._resolve_upload_file(arguments, context)
        client = self._new_http_client()
        try:
            response = await self._post_upload(client, server, blob, name)
            if response.status_code == 409:
                # `/images` 要求这个 token 已有会话；boot 是幂等的。
                try:
                    body = response.json()
                except ValueError:
                    body = {}
                if isinstance(body, dict) and (
                    body.get("code") == "E_MCP-02"
                    or "没有会话" in str(body.get("detail") or "")
                ):
                    await self._boot_upload_target(
                        client, server, str(arguments.get("board") or "qemu-virt")
                    )
                    response = await self._post_upload(client, server, blob, name)
            payload = self._upload_payload(response)
        finally:
            await client.aclose()
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        bytes_sent = int(data.get("bytes") or len(blob))
        kind = str(data.get("kind") or "?")
        segments = data.get("segments") or []
        seg = ""
        if isinstance(segments, list) and segments:
            parts = []
            for item in segments:
                if not isinstance(item, dict):
                    continue
                try:
                    base = int(item.get("base") or 0)
                    size = int(item.get("size") or 0)
                except (TypeError, ValueError):
                    continue
                parts.append(f"[{base:#x}+{size}]")
            if parts:
                seg = "，段 " + ", ".join(parts)
        entry = data.get("entry")
        entry_text = f"，entry={entry:#x}" if isinstance(entry, int) else ""
        session_id = str(data.get("session_id") or "")
        text = f"已上传 {name}：{bytes_sent} B，{kind}{entry_text}{seg}"
        if session_id:
            text += f" → {session_id}"
        return ToolResult(
            value=text,
            meta={
                "upload": {
                    "server": server_name,
                    "path": rel,
                    "name": name,
                    "bytes": bytes_sent,
                    "kind": kind,
                    "session_id": session_id,
                }
            },
        )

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
        if name == UPLOAD_TOOL:
            return await self._upload_image_file(arguments, context=context)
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
    #: 允许 agent 用原始字节上传到的 MCP server 名；空 = 不注册 `upload_image_file`。
    image_upload_server: str = DEFAULT_UPLOAD_SERVER
    #: 上传端点；server.url 以 `/mcp`、`/sse` 结尾时替换掉最后一段。
    image_upload_path: str = DEFAULT_UPLOAD_PATH
    #: 单文件上限（字节），与 rsim 的 MAX_UPLOAD 对齐。
    image_upload_max_bytes: int = DEFAULT_UPLOAD_MAX_BYTES
    #: 上传超时（秒）。
    image_upload_timeout_s: float = DEFAULT_UPLOAD_TIMEOUT_S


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
        runtime = McpRuntime(
            servers,
            registry_path=path,
            upload_server=ctx.config.image_upload_server,
            upload_path=ctx.config.image_upload_path,
            upload_max_bytes=ctx.config.image_upload_max_bytes,
            upload_timeout_s=ctx.config.image_upload_timeout_s,
            access=lambda: ctx.capabilities.get(ACCESS_CONTROL_CAPABILITY),
        )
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

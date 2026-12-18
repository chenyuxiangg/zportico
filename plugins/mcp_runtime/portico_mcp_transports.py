"""MCP 的三种传输实现：stdio、Streamable HTTP、旧式 HTTP+SSE。

MCP 把 JSON-RPC 报文和传输拆开，所以同一个 server 的 `tools/list` / `tools/call`
在这里只写一次（`_Session.request`），三种传输各自只负责「一条消息怎么发出去、
响应怎么收回来」：

- `_StdioSession`：子进程 stdin/stdout，一行一条消息。
- `_HttpSession`：Streamable HTTP（2025-03-26 起）。一条 URL；POST 一条消息，
  server 可以直接回 JSON，也可以回 SSE 流。会话状态在 `Mcp-Session-Id` 头里。
- `_SseSession`：旧式 HTTP+SSE（2024-11-05）。GET 开一条长流，流上第一条
  `endpoint` 事件给出 POST 地址，响应再从这条流上回来。

放在独立模块是为了让主模块不因为传输细节膨胀；两者互不 import，避免循环。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any
from urllib.parse import urljoin

import httpx

LOGGER = logging.getLogger("portico.plugin.mcp.runtime")

#: 握手时申报的协议版本；server 回自己的版本即可（不严格校验）。
PROTOCOL_VERSION = "2024-11-05"

#: 单次握手/列举最多读多少行，防止 server 往 stdout 灌日志把内存吃满。
MAX_HANDSHAKE_LINES = 200

#: 单次请求最多读多少个 SSE 事件（HTTP 传输同样需要上限，防止对端无限推送）。
MAX_SSE_EVENTS = 500

#: Streamable HTTP 的 POST 必须同时接受 JSON 与 SSE 两种响应，否则严格实现回 406。
ACCEPT_BOTH = "application/json, text/event-stream"


def client_version() -> str:
    """握手时上报的客户端版本；取不到不该让握手失败。"""
    try:
        from portico import __version__

        return __version__
    except Exception:  # noqa: BLE001 - 版本号只是元信息
        return "0"


def parse_sse_block(block: str) -> tuple[str, str] | None:
    """解析一个 SSE 事件块，返回 (event, data)；没有 data 行则返回 None。

    只取 `event` 与 `data`：MCP 用不到 id/retry，忽略比记着却不处理更安全。
    """
    event = "message"
    data: list[str] = []
    for line in block.splitlines():
        if not line or line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if not data:
        return None
    return event, "\n".join(data)


class _Session:
    """一次 MCP 会话的公共部分：握手、请求编号、超时换算。"""

    def __init__(self, *, timeout_ms: int) -> None:
        self._timeout_s = max(0.1, timeout_ms / 1000)
        self._next_id = 0

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        raise NotImplementedError

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError

    async def initialize(self) -> dict[str, Any]:
        result = await self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "portico", "version": client_version()},
            },
        )
        await self.notify("notifications/initialized")
        return result

    def _envelope(
        self, method: str, params: dict[str, Any] | None, request_id: int
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        return payload

    @staticmethod
    def _notification(method: str, params: dict[str, Any] | None) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        return payload

    @staticmethod
    def _result_of(message: Any, method: str) -> dict[str, Any]:
        """校验一条 JSON-RPC 响应，返回整条消息（调用方按需取 result）。"""
        if not isinstance(message, dict):
            raise RuntimeError(f"mcp_protocol_error：{method} 的响应不是对象")
        if "error" in message:
            raise RuntimeError(str(message["error"]))
        return message


class _StdioSession(_Session):
    """stdio：一个子进程，逐行 JSON-RPC。"""

    def __init__(self, process: Any, *, timeout_ms: int) -> None:
        super().__init__(timeout_ms=timeout_ms)
        self._process = process

    async def _write(self, payload: dict[str, Any]) -> None:
        stdin = self._process.stdin
        assert stdin is not None
        stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
        await stdin.drain()

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self._write(self._notification(method, params))

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """发一条请求并等对应 id 的响应；其他通知/响应直接跳过。"""
        self._next_id += 1
        request_id = self._next_id
        await self._write(self._envelope(method, params, request_id))
        stdout = self._process.stdout
        assert stdout is not None
        for _ in range(MAX_HANDSHAKE_LINES):
            try:
                line = await asyncio.wait_for(stdout.readline(), timeout=self._timeout_s)
            except TimeoutError:
                raise RuntimeError("mcp_timeout") from None
            if not line:
                raise RuntimeError(f"mcp_server_closed：{method} 未收到响应（server 提前退出）")
            text = line.decode("utf-8", "replace").strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                # server 往 stdout 打日志很常见，跳过而不是整轮失败。
                LOGGER.debug("MCP server 非 JSON 输出（忽略）：%s", text[:200])
                continue
            if not isinstance(message, dict) or message.get("id") != request_id:
                continue
            return self._result_of(message, method)
        raise RuntimeError(f"mcp_protocol_error：{method} 的响应在 {MAX_HANDSHAKE_LINES} 行内没出现")

    async def close(self) -> None:
        process = self._process
        stdin = process.stdin
        if stdin is not None:
            with contextlib.suppress(Exception):
                stdin.close()
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout=2.0)
            except TimeoutError:
                process.kill()
                await process.wait()


class _HttpSession(_Session):
    """Streamable HTTP：一条 URL，POST 收请求，响应可以是 JSON 也可以是 SSE。"""

    def __init__(self, url: str, *, headers: dict[str, str], timeout_ms: int) -> None:
        super().__init__(timeout_ms=timeout_ms)
        self._url = url
        self._headers = dict(headers)
        self._session_id: str | None = None
        self._protocol_version: str | None = None
        self._client = httpx.AsyncClient(timeout=self._timeout_s)

    def _request_headers(self, *, accept: str) -> dict[str, str]:
        headers = {"accept": accept, "content-type": "application/json", **self._headers}
        if self._session_id:
            headers["mcp-session-id"] = self._session_id
        if self._protocol_version:
            headers["mcp-protocol-version"] = self._protocol_version
        return headers

    async def _post(self, payload: dict[str, Any], *, method: str) -> dict[str, Any]:
        headers = self._request_headers(accept=ACCEPT_BOTH)
        try:
            async with self._client.stream(
                "POST", self._url, json=payload, headers=headers
            ) as response:
                self._absorb_session(response)
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")[:500]
                    raise RuntimeError(
                        f"mcp_http_error：{method} 返回 {response.status_code} {body}".strip()
                    )
                if "text/event-stream" in response.headers.get("content-type", ""):
                    return await self._read_sse_for(response, payload.get("id"), method)
                raw = await response.aread()
        except httpx.HTTPError as exc:
            raise RuntimeError(f"mcp_http_error：连不上 {self._url}（{exc}）") from exc
        if not raw.strip():
            # 202 只表示「通知已收下」，没有响应体（notifications/initialized 就是这种）。
            return {}
        try:
            message = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"mcp_protocol_error：{method} 的响应不是 JSON") from exc
        return self._result_of(message, method)

    def _absorb_session(self, response: httpx.Response) -> None:
        """记住 server 发的会话 id 与协商到的协议版本，后续请求都要带上。"""
        session_id = response.headers.get("mcp-session-id")
        if session_id:
            self._session_id = session_id
        version = response.headers.get("mcp-protocol-version")
        if version:
            self._protocol_version = version

    async def _read_sse_for(
        self, response: httpx.Response, request_id: Any, method: str
    ) -> dict[str, Any]:
        """在 SSE 流里等指定 id 的响应；其余事件（进度通知）跳过。"""
        buffer: list[str] = []
        events = 0
        async for line in response.aiter_lines():
            if line:
                buffer.append(line)
                continue
            parsed = parse_sse_block("\n".join(buffer))
            buffer = []
            if parsed is None:
                continue
            events += 1
            if events > MAX_SSE_EVENTS:
                break
            try:
                message = json.loads(parsed[1])
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict) and message.get("id") == request_id:
                return self._result_of(message, method)
        raise RuntimeError(f"mcp_protocol_error：{method} 的响应没出现在 SSE 流里")

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self._post(self._notification(method, params), method=method)

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        return await self._post(self._envelope(method, params, self._next_id), method=method)

    async def close(self) -> None:
        # 有会话就礼貌地结束（server 可以回 405，不算错）。
        if self._session_id:
            with contextlib.suppress(Exception):
                await self._client.delete(
                    self._url,
                    headers={"mcp-session-id": self._session_id, **self._headers},
                    timeout=self._timeout_s,
                )
        await self._client.aclose()


class _SseSession(_Session):
    """旧式 HTTP+SSE：GET 开流 → `endpoint` 事件给 POST 地址 → 响应回到流上。

    收发分在两条连接上，所以必须先把 GET 流读起来，POST 出去之后才有人接响应。
    """

    def __init__(self, url: str, *, headers: dict[str, str], timeout_ms: int) -> None:
        super().__init__(timeout_ms=timeout_ms)
        self._url = url
        self._headers = dict(headers)
        self._endpoint: str | None = None
        self._client = httpx.AsyncClient(timeout=None)
        self._stream_cm: Any = None
        self._lines: Any = None
        self._buffer: list[str] = []
        self._events = 0

    async def _connect(self) -> None:
        """建立 GET 流并等到带 `endpoint` 的第一个事件。"""
        headers = {"accept": "text/event-stream", **self._headers}
        try:
            self._stream_cm = self._client.stream("GET", self._url, headers=headers)
            response = await asyncio.wait_for(
                self._stream_cm.__aenter__(), timeout=self._timeout_s
            )
        except TimeoutError:
            raise RuntimeError(f"mcp_timeout：{self._url} 没有在超时内建立 SSE 流") from None
        except httpx.HTTPError as exc:
            raise RuntimeError(f"mcp_http_error：连不上 {self._url}（{exc}）") from exc
        if response.status_code >= 400:
            body = (await response.aread()).decode("utf-8", "replace")[:500]
            raise RuntimeError(
                f"mcp_http_error：SSE 握手返回 {response.status_code} {body}".strip()
            )
        self._lines = response.aiter_lines()
        while self._endpoint is None:
            parsed = await self._next_event()
            if parsed is None:
                raise RuntimeError("mcp_protocol_error：SSE 流没有给出 endpoint 事件")
            event, data = parsed
            if event == "endpoint":
                # endpoint 可能是相对路径，按 server URL 解析。
                self._endpoint = urljoin(self._url, data.strip())
        LOGGER.debug("MCP SSE endpoint = %s", self._endpoint)

    async def _next_event(self) -> tuple[str, str] | None:
        """读下一个完整事件；流结束或超过上限返回 None。"""
        while self._events <= MAX_SSE_EVENTS:
            try:
                line = await asyncio.wait_for(
                    self._lines.__anext__(), timeout=self._timeout_s
                )
            except StopAsyncIteration:
                return None
            except TimeoutError:
                raise RuntimeError("mcp_timeout") from None
            if line:
                self._buffer.append(line)
                continue
            if not self._buffer:
                continue
            parsed = parse_sse_block("\n".join(self._buffer))
            self._buffer = []
            self._events += 1
            if parsed is not None:
                return parsed
        return None

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self._endpoint is None:
            await self._connect()
        with contextlib.suppress(httpx.HTTPError):
            await self._client.post(
                self._endpoint, json=self._notification(method, params), headers=self._headers
            )

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._endpoint is None:
            await self._connect()
        self._next_id += 1
        request_id = self._next_id
        try:
            response = await asyncio.wait_for(
                self._client.post(
                    self._endpoint,
                    json=self._envelope(method, params, request_id),
                    headers=self._headers,
                ),
                timeout=self._timeout_s,
            )
        except TimeoutError:
            raise RuntimeError("mcp_timeout") from None
        except httpx.HTTPError as exc:
            raise RuntimeError(f"mcp_http_error：POST {self._endpoint} 失败（{exc}）") from exc
        if response.status_code >= 400:
            body = response.text[:500]
            raise RuntimeError(f"mcp_http_error：{method} 返回 {response.status_code} {body}".strip())
        # 响应不在 POST 的返回体里，而是回到 GET 流上。
        while True:
            parsed = await self._next_event()
            if parsed is None:
                raise RuntimeError(f"mcp_server_closed：{method} 没等到响应（SSE 流已结束）")
            try:
                message = json.loads(parsed[1])
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict) and message.get("id") == request_id:
                return self._result_of(message, method)

    async def close(self) -> None:
        if self._stream_cm is not None:
            with contextlib.suppress(Exception):
                await self._stream_cm.__aexit__(None, None, None)
            self._stream_cm = None
        await self._client.aclose()


__all__ = [
    "ACCEPT_BOTH",
    "MAX_HANDSHAKE_LINES",
    "MAX_SSE_EVENTS",
    "PROTOCOL_VERSION",
    "_HttpSession",
    "_Session",
    "_SseSession",
    "_StdioSession",
    "client_version",
    "parse_sse_block",
]

"""带出网白名单的 HTTP 客户端：越权域名直接拒绝。"""
from __future__ import annotations

import httpx

from .errors import PermissionDenied


def host_allowed(host: str, patterns: list[str]) -> bool:
    host = host.lower()
    for pattern in patterns:
        pattern = pattern.lower()
        # `*` 表示该插件自己负责目标校验（例如 web_fetch 需要任意 URL，
        # 由工具内部做 SSRF/协议/大小限制）。
        if pattern == "*" or pattern == host:
            return True
        if pattern.startswith("*.") and host.endswith(pattern[1:]):
            return True
    return False


class EgressGuard(httpx.AsyncBaseTransport):
    def __init__(
        self,
        allowed: list[str],
        *,
        plugin_id: str,
        inner: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._allowed = list(allowed)
        self._plugin_id = plugin_id
        self._inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not host_allowed(request.url.host, self._allowed):
            raise PermissionDenied(f"插件 {self._plugin_id} 不允许访问域名 {request.url.host}")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def build_http_client(allowed: list[str], *, plugin_id: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=EgressGuard(allowed, plugin_id=plugin_id),
        timeout=httpx.Timeout(60.0, connect=10.0),
        follow_redirects=False,
    )

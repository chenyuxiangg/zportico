"""简单登录鉴权：环境变量密码 + HMAC 签名 Cookie。

单用户网关，不引入用户表：`PORTICO_AUTH_PASSWORD` 为空时鉴权关闭（本地开发），
非空时所有 `/api/` 请求都要带有效会话 Cookie（登录、状态、健康检查除外）。
Cookie 不落库：值是 `expiry.signature`，签名密钥由密码派生；改密码即让旧会话失效。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from http.cookies import SimpleCookie

from starlette.requests import Request
from starlette.responses import JSONResponse

COOKIE_NAME = "portico_session"
DEFAULT_SESSION_HOURS = 24.0

#: 这些路径不需要登录：健康检查、登录/登出/状态。
PUBLIC_API_PATHS = frozenset(
    {
        "/api/v1/health",
        "/api/v1/auth/login",
        "/api/v1/auth/logout",
        "/api/v1/auth/status",
    }
)


def auth_password() -> str:
    """当前密码；空字符串表示关闭鉴权。"""
    return os.environ.get("PORTICO_AUTH_PASSWORD", "")


def auth_enabled() -> bool:
    return bool(auth_password())


def session_hours() -> float:
    raw = os.environ.get("PORTICO_AUTH_SESSION_HOURS", "")
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_SESSION_HOURS
    return value if value > 0 else DEFAULT_SESSION_HOURS


def cookie_secure() -> bool:
    return os.environ.get("PORTICO_AUTH_COOKIE_SECURE", "").lower() in {"1", "true", "yes"}


def _signature(password: str, expiry: int) -> str:
    message = f"portico-session:{expiry}".encode()
    return hmac.new(password.encode("utf-8"), message, hashlib.sha256).hexdigest()


def issue_session(password: str | None = None) -> tuple[str, int]:
    """签发会话：返回 (cookie 值, 有效秒数)。"""
    password = password if password is not None else auth_password()
    max_age = int(session_hours() * 3600)
    expiry = int(time.time()) + max_age
    return f"{expiry}.{_signature(password, expiry)}", max_age


def verify_session(token: str | None, password: str | None = None) -> bool:
    """校验 Cookie 值与过期时间；签名不对/过期都返回 False。"""
    password = password if password is not None else auth_password()
    if not password or not token:
        return False
    expiry_text, _, signature = token.partition(".")
    if not expiry_text.isdigit() or not signature:
        return False
    expiry = int(expiry_text)
    if expiry <= int(time.time()):
        return False
    return hmac.compare_digest(signature, _signature(password, expiry))


def is_authenticated(request: Request) -> bool:
    """请求是否已登录（鉴权关闭时恒为 True）。"""
    password = auth_password()
    if not password:
        return True
    return verify_session(request.cookies.get(COOKIE_NAME), password)


def _cookie_value(scope: dict) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() != b"cookie":
            continue
        jar = SimpleCookie()
        try:
            jar.load(value.decode("latin-1"))
        except Exception:  # noqa: BLE001 - 坏 Cookie 当作未登录
            return None
        morsel = jar.get(COOKIE_NAME)
        return morsel.value if morsel else None
    return None


def _unauthorized(message: str = "请先登录") -> JSONResponse:
    return JSONResponse(
        {"error": {"code": "unauthorized", "message": message}},
        status_code=401,
    )


class AuthMiddleware:
    """纯 ASGI 中间件：鉴权开启时拦下未登录的 `/api/` 请求。"""

    def __init__(self, app):  # type: ignore[no-untyped-def]
        self.app = app

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = (scope.get("path") or "").rstrip("/") or "/"
        password = auth_password()
        if not password or not path.startswith("/api/") or path in PUBLIC_API_PATHS:
            await self.app(scope, receive, send)
            return
        if verify_session(_cookie_value(scope), password):
            await self.app(scope, receive, send)
            return
        response = _unauthorized()
        await response(scope, receive, send)


__all__ = [
    "AuthMiddleware",
    "COOKIE_NAME",
    "PUBLIC_API_PATHS",
    "auth_enabled",
    "auth_password",
    "cookie_secure",
    "is_authenticated",
    "issue_session",
    "session_hours",
    "verify_session",
]

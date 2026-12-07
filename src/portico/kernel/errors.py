"""网关统一错误类型。

对外错误一律序列化为 `{"error": {"code", "message", "request_id"}}`。
"""
from __future__ import annotations

from typing import Any


class GatewayError(Exception):
    """网关错误基类。"""

    code = "internal_error"
    status = 500
    retryable = False

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        status: int | None = None,
        retryable: bool | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message or self.__class__.__name__)
        self.message = message or self.__class__.__name__
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status
        if retryable is not None:
            self.retryable = retryable
        self.details = details or {}

    def to_dict(self, request_id: str | None = None) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if request_id:
            err["request_id"] = request_id
        if self.retryable:
            err["retryable"] = True
        if self.details:
            err["details"] = self.details
        return {"error": err}


class ConfigError(GatewayError):
    code = "config_error"


class ManifestError(ConfigError):
    code = "manifest_error"


class PluginError(GatewayError):
    code = "plugin_error"


class PluginLoadError(PluginError):
    code = "plugin_load_error"


class CapabilityNotFound(GatewayError):
    code = "capability_not_found"
    status = 503


class PermissionDenied(GatewayError):
    code = "permission_denied"
    status = 403


class InvalidRequest(GatewayError):
    code = "invalid_request"
    status = 400


class NotFound(GatewayError):
    code = "not_found"
    status = 404


class AuthError(GatewayError):
    code = "unauthorized"
    status = 401


class Forbidden(GatewayError):
    code = "forbidden"
    status = 403


class Conflict(GatewayError):
    code = "conflict"
    status = 409


class StreamExpired(GatewayError):
    code = "stream_expired"
    status = 409


class RateLimited(GatewayError):
    code = "rate_limited"
    status = 429
    retryable = True


class BudgetExceeded(GatewayError):
    code = "budget_exceeded"
    status = 429


class NoCandidate(GatewayError):
    code = "no_candidate"
    status = 503


class UpstreamError(GatewayError):
    code = "upstream_error"
    status = 502
    retryable = True


class UpstreamTimeout(GatewayError):
    code = "upstream_timeout"
    status = 504
    retryable = True


class RequestCancelled(GatewayError):
    code = "cancelled"
    status = 499

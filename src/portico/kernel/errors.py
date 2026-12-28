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


class ClientOutdated(GatewayError):
    """客户端构建太旧：刷新页面就能解决，不是用户的请求写错了。

    与 `InvalidRequest` 分开，是因为两者的「下一步动作」完全不同：
    参数错要用户改输入，而旧页面只需要刷新。前端按 `code` 给出「刷新页面」按钮，
    并且不对它做自动续传（重发同一份旧请求只会再被拒一次）。
    """

    code = "client_outdated"
    status = 409
    retryable = False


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


class ToolSetInconsistent(GatewayError):
    """提示词宣传了工具，请求里却没有。

    「提示词说有这个工具、请求里没有」是最危险的一种不一致：模型会以为自己
    能调工具，于是把调用写成文本标记（线上真实案例：收件箱派发的一轮没带工具
    定义，DeepSeek 在正文里吐了一整段 `<｜｜DSML｜｜ calls>`，内核当成正常正文
    收下、这一轮还报了 completed）。宁可炸，不可静默降级——这种请求一律不发。
    """

    code = "tool_set_inconsistent"
    status = 500


class ToolCallMarkup(GatewayError):
    """模型把工具调用写成了文本标记，这一轮不能算完成。

    走到这里之前已经做过两级挽救：完整块先解析回真正的 tool_call 直接执行
    （`markup_parse_recover`），解析不了再清洗正文并自动重试一次
    （`markup_retry_limit`）。标记原文只进事件/日志，不进模型历史。
    """

    code = "tool_call_markup"
    status = 502


class DegenerateOutput(GatewayError):
    """模型输出退化成重复字符/分隔符，这一轮不能继续续行。"""

    code = "output_degenerate"
    status = 502

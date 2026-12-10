"""tools.code 的共享错误类型（避免 portico_tools_code 与 zgraph_backend 互相 import）。"""


class ToolError(ValueError):
    """带稳定错误码的工具失败；消息回灌给模型，让它能自己修正。

    继承 `ValueError`：即使调用方只兜底 `ValueError`（runtime 的通用异常处理），
    消息也不会丢。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message

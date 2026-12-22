"""tools.present：把工作区文件声明为交付物，前端渲染文件卡片。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from portico.kernel.access import ACCESS_CONTROL_CAPABILITY
from portico.kernel.fs import is_sensitive_path
from portico.kernel.tooling import ToolResult, ToolSpec
from portico.sdk import PluginBase

PLUGIN_ID = "tools.present"


class PresentProvider:
    plugin_id = PLUGIN_ID

    def __init__(self, access: Any = None) -> None:
        self._access = access

    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="present",
                description=(
                    "Mark a workspace file as a final deliverable. Use for reports, documents, "
                    "and other artifacts the user should open or download; the UI renders a file card."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                requires_approval=False,
                timeout_s=10.0,
                provider=PLUGIN_ID,
            )
        ]

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        if name != "present":
            raise KeyError(f"未知 present 工具：{name}")
        ctx = context or {}
        workspace = str(ctx.get("workspace") or "")
        if not workspace:
            raise ValueError("present 需要工作区")
        raw = str(arguments.get("path") or "").strip()
        if not raw:
            raise ValueError("path 不能为空")
        root = Path(workspace).resolve()
        target = (root / raw).resolve()
        if target != root and root not in target.parents:
            raise ValueError("path 越出工作区")
        if not target.is_file():
            raise ValueError(f"交付物不是文件：{raw}")
        getter = self._access
        if getter is not None:
            try:
                service = getter()
                if service is not None:
                    decision = service.check_path(
                        str(ctx.get("session_id") or ""),
                        target,
                        "read",
                        workspace=workspace,
                    )
                    if not decision.allowed:
                        raise ValueError(f"[permission_denied] {decision.reason}")
            except ValueError:
                raise
            except Exception as exc:  # noqa: BLE001 - 授权失败 fail-closed
                raise ValueError(f"[permission_denied] 授权服务不可用：{exc}") from exc
        rel = str(target.relative_to(root))
        parts = set(Path(rel).parts)
        if is_sensitive_path(rel) or parts & {".env", ".git", "node_modules"}:
            raise ValueError("不能交付敏感文件")
        title = str(arguments.get("title") or target.name).strip() or target.name
        description = str(arguments.get("description") or "").strip()
        meta = {
            "present": {
                "path": rel,
                "title": title,
                "description": description,
                "size": target.stat().st_size,
            }
        }
        return ToolResult(
            value=f"交付文件：{title}\n路径：{rel}\n下载：/api/v1/sessions/{ctx.get('session_id', '')}/download?path={rel}",
            meta=meta,
        )


class Plugin(PluginBase):
    def __init__(self) -> None:
        self._provider: PresentProvider | None = None

    async def setup(self, ctx: Any) -> None:
        self._provider = PresentProvider(
            access=lambda: ctx.capabilities.get(ACCESS_CONTROL_CAPABILITY)
        )
        ctx.capabilities.provide("tool_provider", self._provider, priority=45)

    async def teardown(self) -> None:
        self._provider = None


__all__ = ["Plugin", "PresentProvider"]

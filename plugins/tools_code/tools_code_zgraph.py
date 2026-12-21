"""zgraph-tool-exec 后端（tools_code_zgraph）：把工具交给 zgraph 的沙箱执行器（L1）。

协议见 docs/zgraph-integration.md §1.2：一次调用一进程，JSON stdin/stdout——

请求：`{"workspace": ..., "allow_paths": [], "allow_write_paths": [],
        "allow_bash": true, "tool": "builtin__read", "args": {...},
        "bash_timeout_ms": 120000}`
成功：`{"ok": true, "content": {...}}`
失败：`{"ok": false, "error": {"code": "path_escape", "message": "..."}}`

另有 `--list`（工具 schema）与 `--version`（版本校验，防协议漂移）。

Python 侧不信任 helper 之外的任何路径解析：workspace 由会话上下文给出，
helper 里的 WorkspaceJail + Seatbelt 是第二道防线。
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from portico.kernel.tooling import ToolResult

try:  # 包路径导入（测试）
    from .tools_code_errors import ToolError
except ImportError:  # 内核的扁平模块导入
    from tools_code_errors import ToolError

#: helper 单次调用的硬超时（比 bash 自己的 600s 上限多一点余量给进程开销）。
EXEC_GRACE_S = 20.0


class ZgraphBackend:
    """通过 zgraph-tool-exec 执行一次工具调用。"""

    def __init__(
        self,
        bin_path: str | Path,
        *,
        logger: logging.Logger | None = None,
        expected_version: str | None = None,
        allow_bash: bool = True,
        allow_network: bool = True,
    ) -> None:
        self._bin = str(bin_path)
        self._logger = logger
        self._expected_version = expected_version
        self._allow_bash = allow_bash
        self._allow_network = allow_network
        self._version: str | None = None
        self._tool_names: set[str] | None = None

    @property
    def bin_path(self) -> str:
        return self._bin

    # ---------- 子进程 ----------

    async def _run(
        self, args: list[str], payload: dict[str, Any] | None, *, timeout_s: float
    ) -> Any:
        try:
            proc = await asyncio.create_subprocess_exec(
                self._bin,
                *args,
                stdin=asyncio.subprocess.PIPE
                if payload is not None
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise ToolError(
                "helper_missing", f"无法启动 zgraph-tool-exec（{self._bin}）：{exc}"
            ) from exc
        stdin_payload = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(stdin_payload), timeout=timeout_s
            )
        except TimeoutError as exc:
            raise ToolError("helper_timeout", "zgraph-tool-exec 响应超时，已中止。") from exc
        if proc.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()[:2000]
            raise ToolError(
                "helper_failed",
                f"zgraph-tool-exec 退出码 {proc.returncode}：{detail or '无 stderr'}",
            )
        try:
            return json.loads(stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ToolError(
                "helper_bad_output", f"zgraph-tool-exec 的输出不是合法 JSON：{exc}"
            ) from exc

    # ---------- 探测 ----------

    async def version(self) -> str:
        data = await self._run(["--version"], None, timeout_s=10.0)
        if isinstance(data, dict):
            version = str(data.get("version") or data.get("content") or "")
        else:
            version = str(data).strip()
        if self._expected_version and version and version != self._expected_version:
            raise ToolError(
                "version_mismatch",
                f"zgraph-tool-exec 版本 {version} 与配置要求的 {self._expected_version} 不一致（协议漂移防护）。",
            )
        self._version = version
        return version

    async def list_tools(self) -> list[dict[str, Any]]:
        data = await self._run(["--list"], None, timeout_s=15.0)
        if isinstance(data, dict):
            items = (
                data.get("tools") if isinstance(data.get("tools"), list) else data.get("content")
            )
        else:
            items = data
        if not isinstance(items, list):
            raise ToolError("helper_bad_output", "--list 必须返回工具定义数组")
        self._tool_names = {str(item.get("name")) for item in items if isinstance(item, dict)}
        return [item for item in items if isinstance(item, dict)]

    # ---------- 执行 ----------

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        workspace: str,
        timeout_s: float,
        allow_network: bool | None = None,
        allow_paths: Sequence[str] = (),
        allow_write_paths: Sequence[str] = (),
    ) -> ToolResult:
        """一次工具调用。`bash_timeout_ms` 按 timeout_s 换算交给 helper。

        `allow_network` 不给就用构造时的那份；项目级覆盖会按会话传更严的值。
        `allow_paths` / `allow_write_paths` 是项目级「额外授权目录」：交给
        helper 的 jail 一起做前缀校验，权限语义与 Python 侧 WorkspaceFS 一致
        （可写路径隐含可读，只读路径不能写）。
        """
        if self._tool_names is None:
            await self.list_tools()
        helper_name = name if name.startswith("builtin__") else f"builtin__{name}"
        if self._tool_names and helper_name not in self._tool_names:
            if helper_name == "builtin__bash":
                raise ToolError(
                    "sandbox_unavailable",
                    "helper 没有注册 bash：当前 ADE 可能运行在沙箱里（嵌套 Seatbelt），"
                    "或 allow_bash=false；用非沙箱宿主启动网关后 bash 可用。",
                )
            raise ToolError("unknown_tool", f"zgraph-tool-exec 不提供工具：{helper_name}")
        tool_args = dict(arguments)
        if helper_name == "builtin__write":
            # zgraph 的 write 默认拒绝覆盖（CAS）；Portico 的 write 语义是新建或覆盖，
            # 且调用前已过人工审批，所以这里显式允许覆盖。
            tool_args["overwrite"] = True
        payload: dict[str, Any] = {
            "workspace": workspace,
            "allow_paths": [str(path) for path in allow_paths],
            "allow_write_paths": [str(path) for path in allow_write_paths],
            # 只有 bash 需要 Seatbelt；文件工具走 jail，开启它反而在嵌套沙箱里连读都失败
            "allow_bash": bool(self._allow_bash and helper_name == "builtin__bash"),
            # zgraph-tool-exec 0.5.0 还不读这个字段（硬编码 deny）；协议先带上，
            # 等 helper 重建后 macOS 沙箱与 Linux 的 agent.sandbox_network 保持一致。
            "allow_network": bool(
                (self._allow_network if allow_network is None else allow_network)
                and helper_name == "builtin__bash"
            ),
            "tool": helper_name,
            "args": tool_args,
            "bash_timeout_ms": int(timeout_s * 1000),
        }
        started = time.monotonic()
        data = await self._run([], payload, timeout_s=timeout_s + EXEC_GRACE_S)
        if not data.get("ok"):
            error = data.get("error") or {}
            code = str(error.get("code") or "helper_error")
            message = str(error.get("message") or "zgraph-tool-exec 返回失败")
            if code == "sandbox_init_failed" and "nesting" in message:
                raise ToolError(
                    "sandbox_unavailable",
                    "bash 需要 macOS Seatbelt，但当前 ADE 自己运行在沙箱里（嵌套）；"
                    "用非沙箱宿主启动网关后可用。文件工具不受影响。",
                )
            raise ToolError(code, message)
        content = data.get("content")
        meta: dict[str, Any] = {"backend": "zgraph", "helper": self._bin}
        value: Any = content
        short = helper_name.split("__", 1)[-1]
        if isinstance(content, dict):
            for key in (
                "path",
                "exit_code",
                "sha256",
                "sha256_after",
                "replacements",
                "bytes_written",
                "truncated",
                "cwd",
                "duration_ms",
            ):
                if key in content:
                    meta[key] = content[key]
            # 把界面要的展示元数据补齐（不同工具的结构字段名不一样）
            if short == "read":
                meta.setdefault("path", arguments.get("path"))
                meta["lines"] = content.get("total_lines", content.get("lines"))
            elif short == "glob":
                meta["count"] = content.get("total", len(content.get("paths") or []))
            elif short == "grep":
                meta["matches"] = content.get("total", len(content.get("matches") or []))
            elif short in ("write", "edit"):
                meta.setdefault("path", content.get("path") or arguments.get("path"))
            value = _render_content(helper_name, content)
        meta["duration_ms"] = int((time.monotonic() - started) * 1000)
        return ToolResult(value=value, meta=meta)


def _render_content(tool: str, content: dict[str, Any]) -> str:
    """把 zgraph 的结构化 content 变成回灌给模型的文本；未知形状原样序列化。"""
    # 兼容「直接给了一段 output」的实现（假 helper / 未来 helper 的简化形状）
    if isinstance(content.get("output"), str):
        return content["output"]
    short = tool.split("__", 1)[-1]
    if short == "read" and isinstance(content.get("content"), str):
        text = content["content"]
        numbered = "\n".join(f"{index + 1}\t{line}" for index, line in enumerate(text.splitlines()))
        if content.get("truncated"):
            numbered += "\n…[内容已截断]"
        return numbered or "（空文件）"
    if short == "glob" and isinstance(content.get("paths"), list):
        paths = [str(path) for path in content["paths"]]
        return "\n".join(paths) if paths else "（没有匹配的文件）"
    if short == "grep" and isinstance(content.get("matches"), list):
        lines = [
            f"{match.get('path')}:{match.get('line')}: {match.get('text', '')}"
            for match in content["matches"]
            if isinstance(match, dict)
        ]
        return "\n".join(lines) if lines else "（没有匹配）"
    if short == "write":
        return f"写入 {content.get('bytes_written', 0)} 字节到 {content.get('path', '')}"
    if short == "edit":
        return f"编辑 {content.get('path', '')}：替换 {content.get('replacements', 0)} 处"
    if short == "bash":
        sections: list[str] = []
        if content.get("stdout"):
            sections.append("[stdout]\n" + str(content["stdout"]))
        if content.get("stderr"):
            sections.append("[stderr]\n" + str(content["stderr"]))
        summary = "\n".join(sections) if sections else "（无输出）"
        exit_code = content.get("exit_code")
        summary += f"\n[exit code: {exit_code if exit_code is not None else 'killed'}]"
        return summary
    return json.dumps(content, ensure_ascii=False)


#: 随插件分发的 macOS arm64 二进制（设计 §1：只带一个预编译二进制）。
BUNDLED_BIN = Path(__file__).parent / "bin" / "zgraph-tool-exec"


def resolve_helper_bin(
    explicit: str | None,
    agent_bin: str | None,
    *,
    logger: logging.Logger | None = None,
) -> str | None:
    """解析 helper 路径：显式配置 > 内核 agent 段 > 随包二进制 > PATH。"""
    fallbacks = [str(BUNDLED_BIN)] if BUNDLED_BIN.is_file() else []
    for candidate in (explicit, agent_bin, *fallbacks):
        if candidate and Path(candidate).expanduser().is_file():
            return str(Path(candidate).expanduser())
    found = shutil.which("zgraph-tool-exec")
    if found:
        return found
    if explicit or agent_bin:
        if logger:
            logger.warning(
                "配置的 zgraph-tool-exec 不存在（%s / %s），回退到 Python 执行器。"
                "构建命令：cargo build -p zgraph-tool-exec --release",
                explicit,
                agent_bin,
            )
    return None

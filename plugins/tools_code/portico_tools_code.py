"""tools.code：代码 agent 的六个工具（read / glob / grep / write / edit / bash）。

ADE 的工具面，见 docs/design/ade-design-v1.html §3.3 与 docs/mvp-scope.md §3.3：

- 路径安全由内核 `WorkspaceFS` 负责（zgraph jail 语义），工具按会话工作区解析，
  不信任模型传入的绝对路径；
- 上限沿用 zgraph `constants.rs` 的成熟值：read 1 MiB / 10k 行、write 1 MiB、
  结果 32 KiB、grep 100 条、glob 1000/5000、bash 命令 8 KiB / 最大 600s、
  stdout/stderr 各 16 KiB head+tail；
- `write` / `edit` / `bash` 需要人工审批（审批门归 tool.runtime）；
- `bash` 在 macOS 走 zgraph-tool-exec（WorkspaceJail + Seatbelt）；在 Linux
  由 Python 执行器套 bubblewrap（只读根 + 工作区可写；网络由 `sandbox_network`
  控制，默认放开），找不到 bwrap 时 fail-closed（不注册 bash）；
  `bash_sandbox=none` 才退化为「审批 + cwd + env」。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import difflib
import fnmatch
import hashlib
import logging
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from portico.kernel.access import ACCESS_CONTROL_CAPABILITY
from portico.kernel.errors import GatewayError, PermissionDenied
from portico.kernel.fs import SENSITIVE_DIR_NAMES, WorkspaceFS
from portico.kernel.git_identity import DEFAULT_EMAIL, DEFAULT_NAME, git_identity_args
from portico.kernel.sandbox import secret_mask_paths
from portico.kernel.sandbox_policy import path_policy
from portico.kernel.tooling import TOOL_PROVIDER_CAPABILITY, ToolResult, ToolSpec
from portico.sdk import PluginBase

try:  # 包路径导入（测试 / 未来包化）
    from .tools_code_errors import ToolError
    from .tools_code_linux import LINUX_SANDBOX_MODES, build_bwrap_argv, find_bwrap, in_container
    from .tools_code_zgraph import ZgraphBackend, resolve_helper_bin
except ImportError:  # 内核的扁平模块导入（plugin 目录在 sys.path）
    from tools_code_errors import ToolError
    from tools_code_linux import LINUX_SANDBOX_MODES, build_bwrap_argv, find_bwrap, in_container
    from tools_code_zgraph import ZgraphBackend, resolve_helper_bin

LOGGER = logging.getLogger("portico.plugin.tools.code")

PLUGIN_ID = "tools.code"

#: 工具插件自己的提示词 section；不再依赖 kernel/prompt.py 的中心映射。
TOOL_PROMPTS: dict[str, str] = {
    "bash": (
        "## bash\nUse bash for commands, tests, git inspection, and scripts. Prefer short, "
        "diagnostic commands; do not run destructive commands without explaining why. "
        "Do not create or modify workspace files with redirection/heredoc; use write/edit "
        "so the change is reviewable and tracked by the harness."
    ),
    "read": (
        "## read\nRead files before editing. Start with 30–60 lines (offset/limit) instead of "
        "reading a whole long file; expand only where needed. Never assume file contents."
    ),
    "write": "## write\nUse write for new files. For existing files prefer edit to preserve surrounding content.",
    "edit": "## edit\nUse edit for precise replacements. old_string must match exactly and be unique; set replace_all only when intentional.",
    "apply_patch": (
        "## apply_patch\nUse apply_patch for edits across files or separated regions, and when "
        "you only remember a few surrounding lines (e.g. right after context compaction). "
        "Give every hunk enough context lines to match one place; the whole patch is checked "
        "first, and a rejected patch changes nothing."
    ),
    "glob": "## glob\nUse glob to discover files by path pattern before reading or editing.",
    "grep": "## grep\nUse grep to search file contents; follow matches with read when context matters.",
    "read_text_file": "## read_text_file\nRead a UTF-8 text file; use read for large files.",
    "git_sync": "## git_sync\nSync the worktree from the project's main branch before making changes when the branch is stale.",
    "git_commit": "## git_commit\nCommit the current workspace changes on the host side after reviewing the diff; write a concise message.",
    "git_push": "## git_push\nPush after local changes are verified; explain the target branch and any risks first.",
    "now": "## now\nReturn the current time when the user asks for it.",
    "skill": "## skill\nLoad a bundled skill before following its workflow.",
}

# ---------- 上限常量（沿用 zgraph constants.rs） ----------

READ_MAX_BYTES = 1_048_576  # 1 MiB
READ_MAX_LINES = 10_000
RESULT_MAX_CHARS = 32_768  # 32 KiB
WRITE_MAX_BYTES = 1_048_576  # 1 MiB
GREP_MAX_MATCHES = 100
GREP_MAX_FILE_BYTES = 2_097_152  # 2 MiB
GLOB_MAX_MATCHES = 1_000
GLOB_MAX_SCAN = 5_000
BASH_MAX_COMMAND_CHARS = 8_192
BASH_DEFAULT_TIMEOUT_S = 120.0
BASH_MAX_TIMEOUT_S = 600.0
BASH_KILL_GRACE_S = 2.0
OUTPUT_HEAD_CHARS = 16_384  # 16 KiB
OUTPUT_TAIL_CHARS = 16_384  # 16 KiB
DIFF_MAX_CHARS = 20_000
#: 搜索与枚举时永远跳过的目录（敏感 + 常见噪声）。
PRUNE_DIRS = SENSITIVE_DIR_NAMES | {
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}

#: 工作区快照最多扫多少文件；超过就不做 diff（大仓库里宁可退回命令启发式）。
SNAPSHOT_MAX_FILES = 20_000


def _ctx_workspace(context: dict[str, Any] | None) -> str:
    workspace = (context or {}).get("workspace")
    if not workspace:
        raise ToolError("no_workspace", "会话未绑定工作区，无法执行代码工具。")
    return str(workspace)


def _rel(root: Path, target: Path) -> str:
    try:
        return str(target.relative_to(root))
    except ValueError:
        return str(target)


def _meta_diff(old: str, new: str, rel: str) -> dict[str, Any]:
    """统一 diff 与增删行数；diff 超长只保留开头（模型侧看行数，界面看 diff）。"""
    diff = list(
        difflib.unified_diff(
            old.splitlines(),
            new.splitlines(),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
            lineterm="",
        )
    )
    added = sum(1 for line in diff if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))
    text = "\n".join(diff)
    if len(text) > DIFF_MAX_CHARS:
        text = text[:DIFF_MAX_CHARS] + "\n…[diff 已截断]"
    return {"added": added, "removed": removed, "diff": text}


def _walk_files(base: Path) -> Iterator[Path]:
    """遍历 base 下的普通文件，跳过隐藏与噪声目录，产出路径。"""
    for current, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in PRUNE_DIRS]
        for name in sorted(files):
            yield Path(current) / name


def _workspace_snapshot(root: Path) -> dict[str, tuple[int, int]] | None:
    """工作区文件的轻量快照（相对路径 → size/mtime_ns）。

    bash 可以绕过 write/edit 直接写文件（重定向、heredoc、Python 脚本）。这里在
    命令前后各拍一次快照，用 diff 判断它到底改了什么；超过扫描上限则返回 None，
    由调用方退回命令启发式。
    """
    snapshot: dict[str, tuple[int, int]] = {}
    for path in _walk_files(root):
        try:
            stat = path.stat()
        except OSError:
            continue
        snapshot[_rel(root, path)] = (stat.st_size, stat.st_mtime_ns)
        if len(snapshot) > SNAPSHOT_MAX_FILES:
            return None
    return snapshot


def _diff_snapshot(
    before: dict[str, tuple[int, int]] | None,
    after: dict[str, tuple[int, int]] | None,
) -> tuple[list[str], list[str], list[str]]:
    """(修改, 新增, 删除)；任一快照不可用就返回空（不误判）。"""
    if before is None or after is None:
        return [], [], []
    changed = sorted(
        path for path in before.keys() & after.keys() if before[path] != after[path]
    )
    created = sorted(after.keys() - before.keys())
    deleted = sorted(before.keys() - after.keys())
    return changed, created, deleted


# ---------- 只读工具 ----------


def _read(arguments: dict[str, Any], fs: WorkspaceFS) -> ToolResult:
    root = fs.root
    target = fs.resolve(str(arguments.get("path") or ""))
    rel = _rel(root, target)
    if not target.is_file():
        raise ToolError("not_a_file", f"目标不是文件：{rel}")
    data = target.read_bytes()
    if b"\0" in data[:8192]:
        raise ToolError("binary_file", f"疑似二进制文件，read 只支持文本：{rel}")
    if len(data) > READ_MAX_BYTES:
        raise ToolError(
            "file_too_large",
            f"文件超过 {READ_MAX_BYTES // 1024} KiB 上限（{len(data)} 字节），请用 bash 分段查看。",
        )
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    total = len(lines)
    offset = max(0, int(arguments.get("offset") or 0))
    limit = max(1, min(int(arguments.get("limit") or READ_MAX_LINES), READ_MAX_LINES))
    window = lines[offset : offset + limit]
    numbered = "\n".join(f"{n + 1}\t{line}" for n, line in enumerate(window, start=offset))
    truncated = False
    if len(numbered) > RESULT_MAX_CHARS:
        numbered = numbered[:RESULT_MAX_CHARS] + "\n…[输出已截断]"
        truncated = True
    return ToolResult(
        value=numbered or "（空文件）",
        meta={
            "path": rel,
            "lines": total,
            "offset": offset,
            "truncated": truncated or offset + limit < total,
        },
    )


def _glob(arguments: dict[str, Any], fs: WorkspaceFS) -> ToolResult:
    root = fs.root
    pattern = str(arguments.get("pattern") or "").strip()
    if not pattern:
        raise ToolError("invalid_args", "pattern 不能为空")
    base = fs.resolve(str(arguments.get("path") or "."))
    if not base.is_dir():
        raise ToolError("not_a_dir", f"目标不是目录：{_rel(root, base)}")
    matches: list[str] = []
    scanned = 0
    truncated = False
    for path in _walk_files(base):
        scanned += 1
        if scanned > GLOB_MAX_SCAN:
            truncated = True
            break
        rel = _rel(root, path)
        if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(path.name, pattern):
            matches.append(rel)
            if len(matches) >= GLOB_MAX_MATCHES:
                truncated = True
                break
    matches.sort()
    return ToolResult(
        value="\n".join(matches) if matches else "（没有匹配的文件）",
        meta={"count": len(matches), "scanned": scanned, "truncated": truncated},
    )


def _grep(arguments: dict[str, Any], fs: WorkspaceFS) -> ToolResult:
    root = fs.root
    pattern = str(arguments.get("pattern") or "")
    if not pattern.strip():
        raise ToolError("invalid_args", "pattern 不能为空")
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        raise ToolError("invalid_args", f"pattern 不是合法正则：{exc}") from exc
    include = str(arguments.get("include") or "").strip()
    base = fs.resolve(str(arguments.get("path") or "."))
    if not base.is_dir():
        raise ToolError("not_a_dir", f"目标不是目录：{_rel(root, base)}")

    out: list[str] = []
    match_paths: set[str] = set()
    for path in _walk_files(base):
        if len(out) >= GREP_MAX_MATCHES:
            break
        if include and not fnmatch.fnmatch(path.name, include):
            continue
        try:
            if path.stat().st_size > GREP_MAX_FILE_BYTES:
                continue
            with path.open("rb") as fh:
                if b"\0" in fh.read(1024):
                    continue  # 二进制跳过
            rel = _rel(root, path)
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for lineno, line in enumerate(fh, start=1):
                    if regex.search(line):
                        out.append(f"{rel}:{lineno}: {line.rstrip()}")
                        match_paths.add(rel)
                        if len(out) >= GREP_MAX_MATCHES:
                            break
        except OSError:
            continue
    text = "\n".join(out) if out else "（没有匹配）"
    if len(text) > RESULT_MAX_CHARS:
        text = text[:RESULT_MAX_CHARS] + "\n…[输出已截断]"
    return ToolResult(
        value=text,
        meta={
            "matches": len(out),
            "files": len(match_paths),
            "truncated": len(out) >= GREP_MAX_MATCHES,
        },
    )


# ---------- 写入工具（需审批） ----------


def _write(arguments: dict[str, Any], fs: WorkspaceFS) -> ToolResult:
    root = fs.root
    rel_path = str(arguments.get("path") or "")
    content = str(arguments.get("content") or "")
    if len(content.encode("utf-8")) > WRITE_MAX_BYTES:
        raise ToolError(
            "content_too_large",
            f"内容超过 {WRITE_MAX_BYTES // 1024} KiB 上限，请拆分或用 bash 追加。",
        )
    target = fs.resolve(rel_path, write=True)
    rel = _rel(root, target)
    existed = target.is_file()
    old = target.read_text(encoding="utf-8", errors="replace") if existed else ""
    fs.write_text(rel_path, content)
    meta = _meta_diff(old, content, rel)
    meta["path"] = rel
    meta["created"] = not existed
    verb = "更新" if existed else "新建"
    summary = (
        f"{verb} {rel}：{len(content.encode('utf-8'))} 字节（+{meta['added']} −{meta['removed']}）"
    )
    return ToolResult(value=summary, meta=meta)


def _edit(arguments: dict[str, Any], fs: WorkspaceFS) -> ToolResult:
    rel_path = str(arguments.get("path") or "")
    old_string = str(arguments.get("old_string") or "")
    new_string = str(arguments.get("new_string") or "")
    replace_all = bool(arguments.get("replace_all") or False)
    if not old_string:
        raise ToolError("invalid_args", "old_string 不能为空")
    text = fs.read_text(rel_path)
    count = text.count(old_string)
    if count == 0:
        raise ToolError(
            "no_match",
            f"old_string 在 {rel_path} 里没有匹配（0 处）。请先 read 确认内容，再逐字复制。",
        )
    if count > 1 and not replace_all:
        raise ToolError(
            "ambiguous_match",
            f"old_string 在 {rel_path} 里匹配 {count} 处。请扩大上下文让它唯一，或传 replace_all=true。",
        )
    new_text = (
        text.replace(old_string, new_string)
        if replace_all
        else text.replace(old_string, new_string, 1)
    )
    if len(new_text.encode("utf-8")) > WRITE_MAX_BYTES:
        raise ToolError(
            "content_too_large", f"编辑后的文件超过 {WRITE_MAX_BYTES // 1024} KiB 上限。"
        )
    fs.write_text(rel_path, new_text)
    meta = _meta_diff(text, new_text, rel_path)
    meta["path"] = rel_path
    meta["replacements"] = count if replace_all else 1
    summary = (
        f"编辑 {rel_path}：替换 {meta['replacements']} 处（+{meta['added']} −{meta['removed']}）"
    )
    return ToolResult(value=summary, meta=meta)


# ---------- apply_patch（需审批） ----------

PATCH_BEGIN = "*** Begin Patch"
PATCH_END = "*** End Patch"


def _parse_patch(raw: str) -> list[dict[str, Any]]:
    """解析 Codex 式补丁：Add / Update / Delete / Move + `@@` 上下文段。"""
    lines = raw.splitlines()
    try:
        start = next(index for index, line in enumerate(lines) if line.strip() == PATCH_BEGIN)
    except StopIteration:
        raise ToolError("invalid_patch", f"补丁必须以「{PATCH_BEGIN}」开头") from None
    ops: list[dict[str, Any]] = []
    index = start + 1
    while index < len(lines):
        line = lines[index]
        if line.strip() == PATCH_END:
            return ops
        if not line.strip():
            index += 1
            continue
        if line.startswith("*** Add File: "):
            path = line[len("*** Add File: ") :].strip()
            index += 1
            body: list[str] = []
            while index < len(lines) and lines[index].startswith("+"):
                body.append(lines[index][1:])
                index += 1
            if not body:
                raise ToolError("invalid_patch", f"新增文件 {path} 没有任何 + 内容行")
            ops.append({"op": "add", "path": path, "content": "\n".join(body) + "\n"})
            continue
        if line.startswith("*** Delete File: "):
            ops.append({"op": "delete", "path": line[len("*** Delete File: ") :].strip()})
            index += 1
            continue
        if line.startswith("*** Update File: "):
            path = line[len("*** Update File: ") :].strip()
            index += 1
            move: str | None = None
            if index < len(lines) and lines[index].startswith("*** Move to: "):
                move = lines[index][len("*** Move to: ") :].strip()
                index += 1
            hunks: list[dict[str, Any]] = []
            while index < len(lines) and lines[index].startswith("@@"):
                header = lines[index][2:].strip()
                index += 1
                body = []
                while index < len(lines) and lines[index][:1] in (" ", "+", "-"):
                    body.append(lines[index])
                    index += 1
                if not body:
                    raise ToolError("invalid_patch", f"{path}: @@ 段里没有内容行")
                hunks.append({"header": header, "body": body})
            if not hunks:
                raise ToolError("invalid_patch", f"{path}: 更新文件至少要有一个 @@ 段")
            ops.append({"op": "update", "path": path, "move": move, "hunks": hunks})
            continue
        raise ToolError("invalid_patch", f"无法识别的补丁行：{line[:120]}")
    raise ToolError("invalid_patch", f"补丁缺少「{PATCH_END}」")


def _find_lines(lines: list[str], wanted: list[str], start: int) -> int | None:
    """从 `start` 起找一段完全相同的连续行，返回下标。"""
    if not wanted:
        return start
    last = len(lines) - len(wanted)
    for at in range(max(0, start), last + 1):
        if lines[at : at + len(wanted)] == wanted:
            return at
    return None


def _apply_hunks(text: str, hunks: list[dict[str, Any]], rel: str) -> str:
    """把一段 hunk 应用到文本：按 `@@` 定位，再从光标往后找原文。"""
    lines = text.splitlines()
    cursor = 0
    for number, hunk in enumerate(hunks, start=1):
        header = str(hunk["header"] or "")
        if header:
            found = next(
                (at for at in range(cursor, len(lines)) if header in lines[at]), None
            )
            if found is None:
                raise ToolError(
                    "patch_no_match",
                    f"{rel}: 第 {number} 段找不到 @@ 定位行「{header}」",
                )
            cursor = found
        body: list[str] = hunk["body"]
        old = [line[1:] for line in body if line[0] in (" ", "-")]
        new = [line[1:] for line in body if line[0] in (" ", "+")]
        if old:
            at = _find_lines(lines, old, cursor)
            if at is None:
                raise ToolError(
                    "patch_no_match",
                    f"{rel}: 第 {number} 段原文对不上（从第 {cursor + 1} 行起找不到这 {len(old)} 行）",
                )
            lines[at : at + len(old)] = new
            cursor = at + len(new)
        else:
            lines[cursor:cursor] = new
            cursor += len(new)
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def _apply_patch(arguments: dict[str, Any], fs: WorkspaceFS) -> ToolResult:
    """整包预检后再落盘：任一 hunk 对不上就零改动（对齐 DSH 的 apply_patch 语义）。"""
    raw = str(arguments.get("input") or "")
    if not raw.strip():
        raise ToolError("invalid_args", "input 不能为空")
    ops = _parse_patch(raw)
    if not ops:
        raise ToolError("invalid_patch", "补丁里没有任何操作")
    root = fs.root
    writing: dict[str, str] = {}
    deleting: list[str] = []
    summary: list[str] = []
    files: list[str] = []
    total_added = 0
    total_removed = 0

    def _check_size(rel: str, content: str) -> None:
        if len(content.encode("utf-8")) > WRITE_MAX_BYTES:
            raise ToolError(
                "content_too_large",
                f"{rel} 超过 {WRITE_MAX_BYTES // 1024} KiB 上限，请拆成多次补丁。",
            )

    for number, op in enumerate(ops, start=1):
        raw_path = str(op.get("path") or "").strip()
        if not raw_path:
            raise ToolError("invalid_patch", f"第 {number} 个操作没有路径")
        target = fs.resolve(raw_path, write=True)
        rel = _rel(root, target)
        kind = str(op["op"])
        if kind == "add":
            if target.exists():
                raise ToolError("patch_exists", f"{rel} 已存在；改已有文件请用 Update")
            content = str(op["content"])
            _check_size(rel, content)
            writing[rel] = content
            files.append(rel)
            summary.append(f"新建 {rel}（{len(content.splitlines())} 行）")
            total_added += len(content.splitlines())
            continue
        if kind == "delete":
            if not target.is_file():
                raise ToolError("patch_missing", f"{rel} 不存在，无法删除")
            current = fs.read_text(rel)
            deleting.append(rel)
            files.append(rel)
            summary.append(f"删除 {rel}")
            total_removed += len(current.splitlines())
            continue
        # update
        current = writing.get(rel)
        if current is None:
            if not target.is_file():
                raise ToolError("patch_missing", f"{rel} 不存在，无法更新")
            current = fs.read_text(rel)
        updated = _apply_hunks(current, op["hunks"], rel)
        _check_size(rel, updated)
        stats = _meta_diff(current, updated, rel)
        total_added += stats["added"]
        total_removed += stats["removed"]
        move = op.get("move")
        if move:
            dest = fs.resolve(str(move), write=True)
            dest_rel = _rel(root, dest)
            if dest.exists():
                raise ToolError("patch_exists", f"移动目标 {dest_rel} 已存在")
            writing.pop(rel, None)
            writing[dest_rel] = updated
            deleting.append(rel)
            files.extend([rel, dest_rel])
            summary.append(
                f"移动并更新 {rel} → {dest_rel}"
                f"（{len(op['hunks'])} 段，+{stats['added']} −{stats['removed']}）"
            )
        else:
            writing[rel] = updated
            files.append(rel)
            summary.append(
                f"更新 {rel}（{len(op['hunks'])} 段，+{stats['added']} −{stats['removed']}）"
            )

    # 预检全过才开始动盘：先写后删，移动时目标已写好再删源文件。
    for rel, content in writing.items():
        fs.write_text(rel, content)
    for rel in dict.fromkeys(deleting):
        if rel in writing:
            continue
        fs.resolve(rel, write=True).unlink()
    return ToolResult(
        value="\n".join(summary),
        meta={
            "files": list(dict.fromkeys(files)),
            "operations": len(ops),
            "added": total_added,
            "removed": total_removed,
        },
    )


# ---------- bash（需审批） ----------


def _head_tail(data: bytes, head: int = OUTPUT_HEAD_CHARS, tail: int = OUTPUT_TAIL_CHARS) -> bytes:
    if len(data) <= head + tail:
        return data
    marker = "\n…[输出已截断]…\n".encode()
    return data[:head] + marker + data[-tail:]


def _build_env(workspace: Path) -> dict[str, str]:
    """环境变量收敛：只留 PATH/HOME/LANG/LC_*/TERM，HOME 与 TMPDIR 固定到工作区。"""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(workspace)}
    for key, value in os.environ.items():
        if key.startswith("LC_") or key in ("LANG", "TERM"):
            env[key] = value
    tmp = workspace / ".tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(tmp)
    return env


async def _bash(
    arguments: dict[str, Any],
    fs: WorkspaceFS,
    cfg: Config,
    mask_paths: Sequence[str],
    optional_mask_paths: Sequence[str] = (),
    env_overrides: dict[str, str] | None = None,
) -> ToolResult:
    root = fs.root
    command = str(arguments.get("command") or "")
    if not command.strip():
        raise ToolError("invalid_args", "command 不能为空")
    if len(command.encode("utf-8")) > cfg.bash_max_command_chars:
        raise ToolError("command_too_long", f"命令超过 {cfg.bash_max_command_chars} 字符上限。")
    timeout = min(
        max(1.0, float(arguments.get("timeout_s") or cfg.bash_default_timeout_s)),
        cfg.bash_max_timeout_s,
    )
    bash_bin = shutil.which("bash") or "/bin/bash"
    env = _build_env(root)
    if env_overrides:
        env.update({str(k): str(v) for k, v in env_overrides.items()})
    mode = cfg.bash_sandbox
    sandbox = "none"
    argv: list[str] = []
    if mode != "none":
        enabled = mode == "bwrap" or (mode == "auto" and sys.platform.startswith("linux"))
        if enabled:
            bwrap = find_bwrap(cfg.bwrap_bin)
            if bwrap is None:
                raise ToolError(
                    "sandbox_unavailable",
                    "bash 需要 bubblewrap（bwrap）才能在 Linux 上启用沙箱；"
                    "安装 bwrap 或把 agent.bash_sandbox 设为 none（不建议）。",
                )
            try:
                argv = build_bwrap_argv(
                    bwrap=bwrap,
                    workspace=root,
                    command=command,
                    env=env,
                    mask_paths=mask_paths,
                    optional_mask_paths=optional_mask_paths,
                    # 项目级额外授权可写的目录：与文件工具的围栏保持一致，
                    # 否则「read 能看、bash 里 cat 不到」会自相矛盾。
                    extra_write_roots=fs.extra_write_roots,
                    bash=bash_bin,
                    # Docker 的嵌套 user namespace 里挂不了新 /proc；其余隔离不受影响
                    mount_proc=not in_container(),
                    allow_network=cfg.sandbox_network,
                )
            except ValueError as exc:
                # 遮蔽路径缺失 = 沙箱保证不了，直接报不可用（不降级成无沙箱）。
                raise ToolError("sandbox_unavailable", str(exc)) from exc
            sandbox = "bwrap"
    if not argv:
        argv = [bash_bin, "--noprofile", "--norc", "-c", command]
    started = time.monotonic()
    # bash 可能通过重定向/heredoc/脚本写文件：命令前后各拍一次工作区快照，
    # 让「有没有产生写操作」不依赖命令文本猜测。
    before_snapshot = await asyncio.to_thread(_workspace_snapshot, root)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(root),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise ToolError("spawn_failed", f"无法启动 bash：{exc}") from exc

    timed_out = False
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        timed_out = True
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=BASH_KILL_GRACE_S)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            stdout, stderr = await proc.communicate()

    duration_ms = int((time.monotonic() - started) * 1000)
    after_snapshot = await asyncio.to_thread(_workspace_snapshot, root)
    changed_files, created_files, deleted_files = _diff_snapshot(
        before_snapshot, after_snapshot
    )
    sections = []
    if stdout:
        sections.append("[stdout]\n" + _head_tail(stdout).decode("utf-8", errors="replace"))
    if stderr:
        sections.append("[stderr]\n" + _head_tail(stderr).decode("utf-8", errors="replace"))
    if timed_out:
        sections.append(f"[超时] 命令超过 {timeout:g} 秒，进程组已被终止。")
    if changed_files or created_files or deleted_files:
        sections.append(
            f"[文件变化] 修改 {len(changed_files)} / 新增 {len(created_files)} / "
            f"删除 {len(deleted_files)}"
        )
    exit_code: int | None = proc.returncode
    meta: dict[str, Any] = {
        "command": command,
        "cwd": str(root),
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "timed_out": timed_out,
        "sandbox": sandbox,
        "changed_files": changed_files,
        "created_files": created_files,
        "deleted_files": deleted_files,
    }
    summary = "\n".join(sections) if sections else "（无输出）"
    summary += f"\n[exit code: {exit_code if exit_code is not None else 'killed'}]"
    return ToolResult(value=summary, meta=meta)


# ---------- git push（host 侧，审批门控） ----------

_PROTECTED_BRANCHES = {"main", "master"}
_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def _github_https_push_url(remote_url: str) -> str | None:
    """把 GitHub SSH remote 转成 HTTPS（令牌走 HTTP header，不写进 URL）。"""
    value = remote_url.strip()
    match = re.match(r"^git@github\.com:([^/]+/[^/]+?)(?:\.git)?$", value)
    if match:
        return f"https://github.com/{match.group(1)}.git"
    match = re.match(r"^ssh://git@github\.com/([^/]+/[^/]+?)(?:\.git)?$", value)
    if match:
        return f"https://github.com/{match.group(1)}.git"
    return None


def _github_ssh_url(remote_url: str) -> str | None:
    """认出「本来就是 GitHub SSH 地址」的远端；不是则返回 None。

    与 `_github_https_push_url` 互逆：远端既然已经是 SSH 形式、这台机器上又配了
    专用私钥，就直接走 SSH 推 —— 不改写地址、不需要令牌，密钥本身也不会出现在
    URL 或进程参数里（比塞令牌更干净）。
    """
    value = remote_url.strip()
    if re.match(r"^git@github\.com:[^/]+/[^/]+?(?:\.git)?$", value):
        return value
    if re.match(r"^ssh://git@github\.com/[^/]+/[^/]+?(?:\.git)?$", value):
        return value
    return None


def _ssh_identity_available(host: str, *, env: dict[str, str]) -> bool:
    """宿主上有没有一把能用的 SSH 私钥（只读本地文件，不联网）。

    用 `ssh -G <host>` 让 ssh 自己算出 identityfile 列表（读的是 ~/.ssh/config 里
    的 Host 段），再逐个看文件在不在 —— 这样判断的就是 ssh 真正会用的那把钥匙，
    不用自己解析 ssh 配置、也不用猜默认文件名。

    `~` 的展开必须跟 ssh 一致：OpenSSH 用 passwd 里的 home，不是 $HOME
    （systemd 单元里 ProtectHome=read-only，换账号跑 ssh 时两者可能不是同一个目录）。

    ssh 不在、读不到配置、没找到私钥，都算「没有可用身份」。
    """
    try:
        proc = subprocess.run(
            ["ssh", "-G", host],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    try:
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        home = Path.home()
    for line in proc.stdout.splitlines():
        key, _, value = line.partition(" ")
        if key.strip() != "identityfile":
            continue
        raw = value.strip().strip('"')
        if raw == "~":
            raw = str(home)
        elif raw.startswith("~/"):
            raw = str(home / raw[2:])
        if Path(raw).is_file():
            return True
    return False


async def _run_host_git(
    root: Path, args: list[str], *, env: dict[str, str], timeout_s: float
) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(root),
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.communicate()
        raise ToolError("git_push_timeout", f"git push 超过 {timeout_s:g} 秒，已终止。") from None
    return proc.returncode or 0, stdout, stderr


#: 部署漏配 git 身份时的兜底署名，与 `deploy/gitconfig` 及 kernel 里的默认值一致。
_FALLBACK_GIT_NAME = DEFAULT_NAME
_FALLBACK_GIT_EMAIL = DEFAULT_EMAIL


async def _git_commit(arguments: dict[str, Any], fs: WorkspaceFS) -> ToolResult:
    """在宿主进程提交当前工作区；沙箱里不碰 `.git`（worktree 的 gitdir 在只读区）。"""
    root = fs.root
    if not (root / ".git").exists():
        raise ToolError("not_a_repo", "当前工作区不是 git 仓库，无法提交。")
    message = str(arguments.get("message") or "").strip()
    if not message:
        raise ToolError("invalid_args", "提交信息不能为空")
    if len(message.encode("utf-8")) > 8192:
        raise ToolError("invalid_args", "提交信息超过 8192 字节")
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
    }
    # 宿主原生部署下服务账号没有 ~/.gitconfig（systemd ProtectHome=read-only），
    # 不内联补身份的话这里一律 Author identity unknown。`-c` 只在确实缺身份时
    # 出现，且不写任何配置文件（用户仓库与 ~/.gitconfig 都不碰）。
    identity = git_identity_args(cwd=str(root), base_env=env)
    # 用了兜底身份就在结果里标出来，便于审计「这次提交是谁签的」。
    identity_fallback = bool(identity)
    started = time.monotonic()
    code, out, err = await _run_host_git(
        root, [*identity, "add", "-A"], env=env, timeout_s=30
    )
    if code != 0:
        detail = (out + err).decode("utf-8", errors="replace").strip()
        raise ToolError("git_commit_failed", f"git add 失败：{_tail_text(detail, 500)}")
    code, stdout, stderr = await _run_host_git(
        root, [*identity, "commit", "-m", message], env=env, timeout_s=60
    )
    text = (stdout + stderr).decode("utf-8", errors="replace").strip()
    if code != 0:
        lowered = text.lower()
        if "nothing to commit" in lowered or "no changes added" in lowered:
            raise ToolError("nothing_to_commit", "工作区没有可提交的改动。")
        raise ToolError("git_commit_failed", _tail_text(text, 800) or "git commit 失败")
    code, head, _ = await _run_host_git(root, ["rev-parse", "--short", "HEAD"], env=env, timeout_s=15)
    sha = head.decode("utf-8", errors="replace").strip() if code == 0 else ""
    duration_ms = int((time.monotonic() - started) * 1000)
    summary = text or "（无输出）"
    if sha:
        summary += f"\n[commit {sha}]"
    if identity_fallback:
        summary += (
            f"\n[提交身份 {_FALLBACK_GIT_NAME} <{_FALLBACK_GIT_EMAIL}>："
            "部署未配置 git 身份，已用兜底署名]"
        )
    return ToolResult(
        value=summary,
        meta={
            "sha": sha,
            "duration_ms": duration_ms,
            "identity_fallback": identity_fallback,
        },
    )


def _tail_text(text: str, limit: int) -> str:
    """错误详情只留尾部；git 的失败原因通常在最后几行。"""
    if len(text) <= limit:
        return text
    return "…[输出已截断]…\n" + text[-limit:]


async def _git_push(
    arguments: dict[str, Any],
    fs: WorkspaceFS,
    *,
    access: Any = None,
    session_id: str = "",
    allow_global_token: bool = False,
    allow_host_ssh: bool = False,
) -> ToolResult:
    """把当前分支推到远端；只在宿主进程执行。

    凭据两条路，按远端形态选：

    - 远端是 GitHub 的 SSH 地址、且这台机器上配了可用的 SSH 私钥 → 直接走 SSH
      推（密钥在 `~/.ssh`，不落 URL、不落进程参数，也不需要令牌）；
    - 否则（远端是 HTTPS，或这台机器没有可用密钥）→ 走 HTTPS + `PORTICO_GIT_TOKEN`
      令牌，令牌放在 HTTP header 里而不是 URL 里。

    选了 SSH 但推送失败（多半是密钥没在 GitHub 那边授权）时，只要令牌还在就自动
    回退一次 HTTPS：不能让一把没配好的钥匙把 agent 的推送能力整个卡死。
    """
    root = fs.root
    if not (root / ".git").exists():
        raise ToolError("not_a_repo", "当前工作区不是 git 仓库，无法推送。")
    token = os.environ.get("PORTICO_GIT_TOKEN", "").strip()
    remote = str(arguments.get("remote") or "origin").strip()
    if not _REMOTE_RE.fullmatch(remote):
        raise ToolError("invalid_args", "remote 名称非法")
    branch_arg = str(arguments.get("branch") or "").strip()

    base_env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
    }
    code, out, err = await _run_host_git(
        root, ["rev-parse", "--abbrev-ref", "HEAD"], env=base_env, timeout_s=30
    )
    if code != 0:
        raise ToolError("git_push_failed", f"无法读取当前分支：{err.decode(errors='replace')[-300:]}")
    current = out.decode(errors="replace").strip()
    branch = branch_arg or current
    if branch == "HEAD" or branch == "":
        raise ToolError("git_push_failed", "当前是 detached HEAD；请指定分支或先切分支。")
    if not _BRANCH_RE.fullmatch(branch) or ".." in branch or branch.endswith("/"):
        raise ToolError("invalid_args", f"分支名非法：{branch}")
    if branch in _PROTECTED_BRANCHES:
        raise ToolError("protected_branch", f"不允许直接推送受保护分支 {branch}。")

    code, out, err = await _run_host_git(
        root, ["remote", "get-url", remote], env=base_env, timeout_s=30
    )
    if code != 0:
        raise ToolError("git_push_failed", f"没有配置远端 {remote}：{err.decode(errors='replace')[-300:]}")
    remote_url = out.decode(errors="replace").strip()
    authz_enforced = False
    credential_name = ""
    credential_value = ""
    if access is not None and session_id:
        try:
            effective = access.effective(session_id)
            authz_enforced = getattr(effective, "mode", "legacy") != "legacy"
        except Exception as exc:  # noqa: BLE001 - 授权解析失败 fail-closed
            raise ToolError("permission_denied", f"授权服务不可用：{exc}") from exc
        if authz_enforced:
            decision = access.check_repo(session_id, remote_url, "push", branch)
            if not decision.allowed:
                with contextlib.suppress(Exception):
                    access.audit_decision(
                        session_id,
                        resource_type="repo",
                        resource=remote_url,
                        action="push",
                        decision=decision,
                    )
                raise ToolError("permission_denied", decision.reason)
            credential = access.repo_credential(session_id, remote_url, "push", branch)
            if credential is not None:
                credential_name = credential.name
                credential_value = credential.value
    ssh_target = _github_ssh_url(remote_url)
    use_ssh = (
        ssh_target is not None
        and (not authz_enforced or allow_host_ssh)
        and await asyncio.to_thread(_ssh_identity_available, "github.com", env=base_env)
    )
    if use_ssh:
        target = ssh_target
    else:
        push_url = _github_https_push_url(remote_url)
        target = push_url or remote_url
    if target.startswith(("http://", "https://")) and not re.fullmatch(
        r"https://github\.com/[^/]+/[^/]+(?:\.git)?", target
    ):
        # 令牌只能发给 github.com；防止仓库配置被改成恶意远端后泄露 PAT
        raise ToolError("unsupported_remote", "git_push 只支持 github.com 的 HTTPS remote。")
    env = dict(base_env)
    if target.startswith(("http://", "https://")):
        if credential_value:
            token = credential_value
        elif authz_enforced and not allow_global_token:
            raise ToolError(
                "credential_missing",
                "当前工作令牌没有为这个仓库配置 credential_secret，且部署未允许回退全局令牌。",
            )
        if not token:
            raise ToolError(
                "git_token_missing",
                "未配置 PORTICO_GIT_TOKEN；请在部署端 .env 中设置 GitHub PAT 后重启。",
            )
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.extraHeader"
        env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {auth}"

    started = time.monotonic()
    code, stdout, stderr = await _run_host_git(
        root,
        ["push", target, f"HEAD:refs/heads/{branch}"],
        env=env,
        timeout_s=180.0,
    )
    # 这次推送实际走的凭据：ssh（专用密钥）/ token（PAT）。
    credential = "token" if target.startswith(("http://", "https://")) else "ssh"
    fallback_note = ""
    if use_ssh and code != 0 and token:
        # SSH 推不动但令牌还在：退回 HTTPS 再推一次，别让一把没授权的钥匙卡死推送。
        fallback_target = _github_https_push_url(remote_url) or remote_url
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        fallback_env = dict(base_env)
        fallback_env["GIT_CONFIG_COUNT"] = "1"
        fallback_env["GIT_CONFIG_KEY_0"] = "http.extraHeader"
        fallback_env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {auth}"
        retry_code, retry_out, retry_err = await _run_host_git(
            root,
            ["push", fallback_target, f"HEAD:refs/heads/{branch}"],
            env=fallback_env,
            timeout_s=180.0,
        )
        if retry_code == 0:
            code, stdout, stderr = retry_code, retry_out, retry_err
            credential = "token"
            fallback_note = "\n[SSH 推送失败，已自动改用 HTTPS + 令牌重试并成功]"
        else:
            note = "\n[SSH 推送失败，改用 HTTPS + 令牌重试也失败]\n".encode()
            stderr = stderr + note + retry_err
    duration_ms = int((time.monotonic() - started) * 1000)
    sections: list[str] = []
    if stdout:
        sections.append("[stdout]\n" + _head_tail(stdout).decode("utf-8", errors="replace"))
    if stderr:
        sections.append("[stderr]\n" + _head_tail(stderr).decode("utf-8", errors="replace"))
    summary = "\n".join(sections) if sections else "（无输出）"
    summary += f"\n[exit code: {code}]"
    summary += fallback_note
    return ToolResult(
        value=summary,
        meta={
            "remote": remote,
            "branch": branch,
            "exit_code": code,
            "duration_ms": duration_ms,
            "credential": credential,
            "credential_name": credential_name,
        },
    )


async def _git_sync(
    arguments: dict[str, Any],
    fs: WorkspaceFS,
    *,
    access: Any = None,
    session_id: str = "",
    allow_global_token: bool = False,
) -> ToolResult:
    """由宿主机 fetch，并把远端基线合并进当前 worktree（不 force、不丢本地改动）。"""
    root = fs.root
    if not (root / ".git").exists():
        raise ToolError("not_a_repo", "当前工作区不是 git 仓库，无法同步。")
    remote = str(arguments.get("remote") or "origin").strip()
    if not _REMOTE_RE.fullmatch(remote):
        raise ToolError("invalid_args", "remote 名称非法")
    authz_enforced = False
    credential_name = ""
    credential_value = ""
    if access is not None and session_id:
        try:
            effective = access.effective(session_id)
            authz_enforced = getattr(effective, "mode", "legacy") != "legacy"
        except Exception as exc:  # noqa: BLE001 - 授权解析失败 fail-closed
            raise ToolError("permission_denied", f"授权服务不可用：{exc}") from exc
        if authz_enforced:
            code, out, err = await _run_host_git(
                fs.root,
                ["remote", "get-url", remote],
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false"},
                timeout_s=30,
            )
            if code != 0:
                raise ToolError(
                    "git_sync_failed",
                    f"没有配置远端 {remote}：{err.decode(errors='replace')[-300:]}",
                )
            remote_url = out.decode(errors="replace").strip()
            decision = access.check_repo(session_id, remote_url, "read")
            if not decision.allowed:
                with contextlib.suppress(Exception):
                    access.audit_decision(
                        session_id,
                        resource_type="repo",
                        resource=remote_url,
                        action="read",
                        decision=decision,
                    )
                raise ToolError("permission_denied", decision.reason)
            credential = access.repo_credential(session_id, remote_url, "read")
            if credential is not None:
                credential_name = credential.name
                credential_value = credential.value
    base = str(arguments.get("base") or "").strip()
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
    }
    token = credential_value or (
        os.environ.get("PORTICO_GIT_TOKEN", "").strip()
        if (not authz_enforced or allow_global_token)
        else ""
    )
    if token:
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.extraHeader"
        env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {auth}"

    async def git(*args: str, timeout: float = 120.0) -> tuple[int, bytes, bytes]:
        return await _run_host_git(root, list(args), env=env, timeout_s=timeout)

    code, out, err = await git("status", "--porcelain")
    if code != 0:
        raise ToolError("git_sync_failed", f"无法检查工作区：{err.decode(errors='replace')[-300:]}")
    if out.strip():
        raise ToolError(
            "dirty_worktree",
            "工作区有未提交改动；请先 commit 或暂存，再同步，避免覆盖现有修改。",
        )

    code, out, err = await git("rev-parse", "--abbrev-ref", "HEAD")
    if code != 0:
        raise ToolError("git_sync_failed", f"无法读取当前分支：{err.decode(errors='replace')[-300:]}")
    branch = out.decode(errors="replace").strip()
    if branch in ("", "HEAD"):
        raise ToolError("git_sync_failed", "当前是 detached HEAD，无法同步。")

    code, _, err = await git("fetch", "--prune", remote, timeout=180.0)
    if code != 0:
        raise ToolError(
            "git_sync_failed",
            f"git fetch {remote} 失败：{err.decode(errors='replace')[-500:]}",
        )

    if not base:
        code, out, _ = await git("rev-parse", "--abbrev-ref", f"{remote}/HEAD")
        if code == 0 and out.decode(errors="replace").strip():
            base = out.decode(errors="replace").strip()
        else:
            for candidate in (f"{remote}/main", f"{remote}/master"):
                code, _, _ = await git("rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}")
                if code == 0:
                    base = candidate
                    break
    if not base:
        raise ToolError("git_sync_failed", f"找不到 {remote} 的默认分支（main/master）")
    if ".." in base or not _BRANCH_RE.fullmatch(base):
        raise ToolError("invalid_args", f"基线分支非法：{base}")

    code, _, err = await git("rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    if code != 0:
        raise ToolError("git_sync_failed", f"基线 {base} 不存在：{err.decode(errors='replace')[-300:]}")

    code, _, _ = await git("merge-base", "--is-ancestor", base, "HEAD")
    if code == 0:
        return ToolResult(
            value=f"已是最新：{branch} 已包含 {base}。",
            meta={
                "branch": branch,
                "base": base,
                "up_to_date": True,
                "credential_name": credential_name,
            },
        )

    # 合并可能生成一个 merge commit —— 同样要提交身份，否则宿主漏配身份时同步会卡住。
    identity = git_identity_args(cwd=str(root), base_env=env)
    identity_fallback = bool(identity)
    code, out, err = await git(*identity, "merge", "--no-edit", base, timeout=180.0)
    if code != 0:
        with contextlib.suppress(Exception):
            await git("merge", "--abort", timeout=30.0)
        raise ToolError(
            "git_sync_conflict",
            f"合并 {base} 失败（已中止合并，工作区保持同步前状态）："
            f"{err.decode(errors='replace')[-800:]}",
        )
    code, head_out, err = await git("rev-parse", "HEAD")
    if code != 0:
        raise ToolError("git_sync_failed", f"合并后读取 HEAD 失败：{err.decode(errors='replace')[-300:]}")
    head = head_out.decode(errors="replace").strip()
    detail = out.decode("utf-8", errors="replace").strip()
    return ToolResult(
        value=(
            f"已同步：{remote}/{base} 已合并进 {branch}\n"
            f"HEAD {head}\n"
            f"{detail[-2000:]}"
        ),
        meta={
            "branch": branch,
            "base": base,
            "head": head,
            "up_to_date": False,
            "identity_fallback": identity_fallback,
            "credential_name": credential_name,
        },
    )


# ---------- 规格 ----------


def _specs(cfg: Config, *, allow_bash: bool) -> list[ToolSpec]:
    defs: dict[str, dict[str, Any]] = {
        "read": {
            "description": (
                "读取工作区里的一个文本文件，返回带行号的内容。文件 ≤1 MiB / 10k 行，结果 ≤32 KiB。"
                "同一次请求里重复读同一段只回引用（传 force=true 可强制重读）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对工作区的路径"},
                    "offset": {"type": "integer", "minimum": 0, "description": "起始行（0 起）"},
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": READ_MAX_LINES,
                        "description": "最多读多少行",
                    },
                    "force": {
                        "type": "boolean",
                        "description": "强制重读已经给过你的同一段内容（默认折叠成引用）",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            "requires_approval": False,
            "timeout_s": 30.0,
        },
        "glob": {
            "description": "按 glob 模式列工作区里的文件（跳过 .git、node_modules 等），最多 1000 条。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "相对路径的 glob，如 src/**/*.py"},
                    "path": {"type": "string", "description": "起始目录（相对工作区，缺省为根）"},
                },
                "required": ["pattern"],
                "additionalProperties": False,
            },
            "requires_approval": False,
            "timeout_s": 30.0,
        },
        "grep": {
            "description": "按正则搜工作区里的文本文件，返回 path:line: text，最多 100 条。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Python 正则"},
                    "path": {"type": "string", "description": "起始目录（相对工作区，缺省为根）"},
                    "include": {"type": "string", "description": "按文件名过滤的 glob，如 *.py"},
                },
                "required": ["pattern"],
                "additionalProperties": False,
            },
            "requires_approval": False,
            "timeout_s": 30.0,
        },
        "write": {
            "description": "新建或覆盖工作区里的一个文本文件（≤1 MiB）。需要人工确认。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对工作区的路径"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            "requires_approval": True,
            "timeout_s": 30.0,
        },
        "edit": {
            "description": "对工作区里的文件做精确字符串替换；old_string 必须唯一（或传 replace_all）。需要人工确认。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对工作区的路径"},
                    "old_string": {"type": "string", "description": "要替换的原文（逐字匹配）"},
                    "new_string": {"type": "string", "description": "替换后的新文"},
                    "replace_all": {
                        "type": "boolean",
                        "description": "替换全部匹配（缺省只允许唯一匹配）",
                    },
                },
                "required": ["path", "old_string", "new_string"],
                "additionalProperties": False,
            },
            "requires_approval": True,
            "timeout_s": 30.0,
        },
        "apply_patch": {
            "description": (
                "用一个补丁一次改多处/多个文件（Codex 式：*** Begin Patch / *** End Patch，"
                "Add / Update / Delete / Move + @@ 上下文段）。只需要改动处周围几行做定位，"
                "不必复述整段原文；整包先预检，任一 hunk 对不上就零改动。需要人工确认。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "input": {
                        "type": "string",
                        "description": (
                            "补丁全文。示例：*** Begin Patch / *** Update File: a.py / "
                            "@@ / 上下文行 / -旧行 / +新行 / *** End Patch"
                        ),
                    }
                },
                "required": ["input"],
                "additionalProperties": False,
            },
            "requires_approval": True,
            "timeout_s": 30.0,
        },
        "bash": {
            "description": "在工作区根目录执行一条 bash 命令（≤8 KiB，≤600s），stdout/stderr 各保留 16 KiB head+tail。需要人工确认。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "要执行的命令",
                        "maxLength": BASH_MAX_COMMAND_CHARS,
                    },
                    "timeout_s": {
                        "type": "number",
                        "minimum": 1,
                        "description": "超时秒数（缺省 120，上限 600）",
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            "requires_approval": True,
            "timeout_s": BASH_MAX_TIMEOUT_S + 15.0,
        },
        "git_commit": {
            "description": "把当前工作区的修改/新增文件提交到 git（宿主侧执行，不进入沙箱）。需要人工确认。",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "提交信息（多行用 \\n）",
                        "minLength": 1,
                        "maxLength": 8192,
                    },
                },
                "required": ["message"],
                "additionalProperties": False,
            },
            "requires_approval": True,
            "timeout_s": 60.0,
        },
        "git_push": {
            "description": "把当前工作区分支推送到 git 远端（origin）。需要人工确认；令牌由部署方配置，不会传给模型。",
            "parameters": {
                "type": "object",
                "properties": {
                    "remote": {
                        "type": "string",
                        "description": "远端名，缺省 origin",
                    },
                    "branch": {
                        "type": "string",
                        "description": "要推送的分支，缺省当前分支（不允许 main/master）",
                    },
                },
                "additionalProperties": False,
            },
            "requires_approval": True,
            "timeout_s": 210.0,
        },
        "git_sync": {
            "description": "由宿主机 fetch 远端，并把基线分支合并进当前 worktree。需要人工确认；工作区必须干净，冲突时自动中止合并。",
            "parameters": {
                "type": "object",
                "properties": {
                    "remote": {"type": "string", "description": "远端名，缺省 origin"},
                    "base": {"type": "string", "description": "基线 ref，缺省远端默认分支（如 origin/main）"},
                },
                "additionalProperties": False,
            },
            "requires_approval": True,
            "timeout_s": 240.0,
        },
    }
    names = [name for name in cfg.enabled_tools if name in defs and (allow_bash or name != "bash")]
    return [ToolSpec(name=name, provider=PLUGIN_ID, **defs[name]) for name in names]


# ---------- 提供者与插件 ----------


class Config(BaseModel):
    """插件配置（`plugins.tools.code.config`）。"""

    model_config = ConfigDict(extra="forbid")

    enabled_tools: list[str] = Field(
        default_factory=lambda: [
            "read",
            "glob",
            "grep",
            "write",
            "edit",
            "apply_patch",
            "bash",
            "git_commit",
            "git_push",
            "git_sync",
        ]
    )
    #: 与内核 agent.allow_bash_sandbox 取与：任一层关掉都不注册 bash（fail-closed）。
    allow_bash: bool = True
    bash_max_command_chars: int = BASH_MAX_COMMAND_CHARS
    bash_default_timeout_s: float = BASH_DEFAULT_TIMEOUT_S
    bash_max_timeout_s: float = BASH_MAX_TIMEOUT_S
    #: 走 zgraph-tool-exec 沙箱执行器（L1，默认开启：随包带 macOS arm64 二进制）；
    #: 探测失败（缺二进制 / 版本不符）时回退 Python 执行器。
    use_zgraph: bool = True
    #: helper 路径；留空则先取内核 agent.zgraph_tool_bin，再走 PATH。
    zgraph_tool_bin: str = ""
    #: 期望的 helper 版本；非空时启动校验，不一致拒绝使用（协议漂移防护）。
    zgraph_version: str = ""
    #: Linux bash 沙箱：auto（Linux 自动用 bwrap）/ bwrap（强制，缺失即失败）/ none（不套沙箱）。
    #: 插件 setup 会用内核 agent.bash_sandbox 覆盖；直接构造 CodeTools 时默认 none（测试/嵌入）。
    bash_sandbox: Literal["auto", "bwrap", "none"] = "none"
    #: 沙箱内 bash 是否允许出网；插件 setup 会用内核 agent.sandbox_network 覆盖。
    sandbox_network: bool = True
    #: bwrap 路径；留空走 PATH（测试或非标准安装用）。
    bwrap_bin: str = ""


class CodeTools:
    """`tool_provider` 能力的实现：六个代码工具。

    `backend` 非空时工具调用走 zgraph-tool-exec（WorkspaceJail + Seatbelt）；
    Python 执行器始终保留，作为 helper 缺失 / 沙箱不可用时的回退。
    """

    plugin_id = PLUGIN_ID

    def __init__(
        self,
        cfg: Config,
        *,
        allow_bash: bool,
        mask_paths: Sequence[str],
        optional_mask_paths: Sequence[str] = (),
        logger: logging.Logger | None = None,
        backend: ZgraphBackend | None = None,
        project_policy: Callable[[], Any] | None = None,
        access: Callable[[], Any] | None = None,
        project_env: Callable[[], Any] | None = None,
    ) -> None:
        self._cfg = cfg
        self._logger = logger
        self._backend = backend
        #: 取项目级沙箱覆盖的解析服务（能力 `project_policy`）；拿不到 = 全继承全局。
        self._project_policy = project_policy
        #: 取工作令牌鉴权服务（能力 `access_control`）；拿不到 = 旧行为。
        self._access = access
        #: 取项目共享环境（能力 `project_env`）；拿不到 = 不注入环境变量、不解锁环境区。
        self._project_env = project_env
        # 宿主敏感路径的遮蔽清单：必须遮蔽的路径不存在时沙箱直接不可用，
        # 不允许「不存在就跳过」——那会让遮蔽在换部署形态后静默失效。
        self._mask_paths = list(mask_paths)
        self._optional_mask_paths = list(optional_mask_paths)
        self._specs = _specs(cfg, allow_bash=allow_bash)
        self._timeouts = {spec.name: spec.timeout_s for spec in self._specs}
        #: 本次请求里读过的区间：key → 内容摘要。命中说明「这段上文已经给过」。
        #: 新请求 / 压缩之后清空（压缩会把上文换掉，再说「已经给过」就是骗人）。
        self._read_seen: dict[tuple[str, str, int, int], str] = {}

    def reset_read_cache(self) -> None:
        """新的一轮开始或压缩发生后调用：之前读过的内容不能再算「已经在上下文里」。"""
        self._read_seen.clear()

    def _dedupe_read(
        self, ctx: dict[str, Any], arguments: dict[str, Any], result: ToolResult
    ) -> ToolResult:
        """同一次请求里重复读同一段：只回引用，不搬第二份正文。

        事故里 68/98 次 read 是纯重复（同一文件同一区间），每一份都进上下文，
        直接把窗口顶满、逼出下一次压缩。`force=true` 可以强制重读。
        """
        if bool(arguments.get("force")):
            return result
        session_id = str((ctx or {}).get("session_id") or "")
        if not session_id:
            return result
        path = str(arguments.get("path") or "")
        meta = result.meta or {}
        offset = int(arguments.get("offset") or meta.get("offset") or 0)
        limit = int(arguments.get("limit") or READ_MAX_LINES)
        key = (session_id, path, offset, limit)
        text = str(result.value or "")
        digest = hashlib.blake2b(
            text.encode("utf-8", "replace"), digest_size=8
        ).hexdigest()
        previous = self._read_seen.get(key)
        self._read_seen[key] = digest
        if previous != digest:
            return result
        lines = len(text.splitlines())
        return ToolResult(
            value=(
                f"（这段内容本次请求里已经给过你：{path} 第 {offset + 1}-{offset + lines} 行，"
                "内容没有变化，上文已有原文。需要原样重看请传 force=true。）"
            ),
            meta={"path": path, "deduped": True, "offset": offset, "lines": lines},
        )

    def _project_executor_policy(self, session_id: str) -> dict[str, Any]:
        """会话所属项目对沙箱的收紧项；拿不到能力 / 出错都当作「没有覆盖」。"""
        getter = self._project_policy
        if getter is None or not session_id:
            return {}
        try:
            service = getter()
            if service is None:
                return {}
            return dict(service.session_executor_policy(session_id) or {})
        except Exception as exc:  # noqa: BLE001 - 覆盖解析失败就退回全局
            if self._logger is not None:
                self._logger.warning("解析项目沙箱覆盖失败（%s）：%s", session_id, exc)
            return {}

    def _project_path_policy(self, session_id: str) -> dict[str, Any]:
        """会话所属项目额外授权的目录（只读 / 可写）；拿不到就当没有。"""
        getter = self._project_policy
        if getter is None or not session_id:
            return {}
        try:
            service = getter()
            if service is None:
                return {}
            policy = service.session_policy(session_id) or {}
            return path_policy(policy)
        except Exception as exc:  # noqa: BLE001 - 覆盖解析失败就退回「只有工作区」
            if self._logger is not None:
                self._logger.warning("解析项目可访问目录失败（%s）：%s", session_id, exc)
            return {}

    def _session_env(self, session_id: str) -> dict[str, Any] | None:
        """取会话的共享环境快照；能力缺失 / 出错都当作没有（不阻断工具）。"""
        getter = self._project_env
        if getter is None or not session_id:
            return None
        try:
            service = getter()
            if service is None:
                return None
            data = service.session_env(session_id)
        except Exception as exc:  # noqa: BLE001 - 环境接不上不能把 bash 弄挂
            if self._logger is not None:
                self._logger.warning("读共享环境失败（%s）：%s", session_id, exc)
            return None
        return data if isinstance(data, dict) and data.get("enabled") else None

    def _env_overrides(self, session_id: str) -> dict[str, str]:
        """共享环境要求注入的变量（PATH 前置拼在这里，其余原样）。"""
        data = self._session_env(session_id)
        if not data:
            return {}
        out = {str(k): str(v) for k, v in (data.get("env") or {}).items() if str(k) != "PATH"}
        prepend = [str(item) for item in (data.get("path_prepend") or []) if str(item).strip()]
        if prepend:
            base = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
            out["PATH"] = ":".join([*prepend, base])
        return out

    def _workspace_fs(self, context: dict[str, Any], workspace: str) -> WorkspaceFS:
        """按会话项目算出围栏：工作区 + 项目额外授权的只读/可写根。

        失败一律退回「只有工作区」——授权信息读不出来时收紧，绝不放宽。
        """
        session_id = str(context.get("session_id") or "")
        policy = self._project_path_policy(session_id)
        extra_read: list[str] = list(policy.get("extra_read_roots") or ())
        extra_write: list[str] = list(policy.get("extra_write_roots") or ())
        # 项目共享环境：部署级可写根（不在项目权限里，因此不走 allow_project_relax）。
        env = self._session_env(session_id)
        if env is not None and env.get("root"):
            target = str(env["root"])
            if str(env.get("mode") or "shared") == "read-only":
                if target not in extra_read:
                    extra_read.append(target)
            elif target not in extra_write:
                extra_write.append(target)
        guard = None
        access = self._access() if self._access is not None and session_id else None
        if access is not None:
            try:
                roots_read, roots_write = access.fs_roots(session_id, workspace=workspace)
                for root in roots_read:
                    text = str(root)
                    if text not in extra_read:
                        extra_read.append(text)
                for root in roots_write:
                    text = str(root)
                    if text not in extra_write:
                        extra_write.append(text)
                guard = access.path_guard(session_id, workspace=workspace)
            except Exception as exc:  # noqa: BLE001 - 授权解析失败按 fail-closed
                if self._logger is not None:
                    self._logger.warning("解析工作令牌路径授权失败（%s）：%s", session_id, exc)

                def deny_all(path: Path, write: bool) -> None:  # noqa: ARG001
                    raise PermissionDenied("授权服务不可用，已拒绝文件访问")

                guard = deny_all
        if not extra_read and not extra_write and guard is None:
            return WorkspaceFS(workspace)
        return WorkspaceFS(
            workspace,
            extra_read=extra_read,
            extra_write=extra_write,
            guard=guard,
        )

    def _effective_sandbox(self, context: dict[str, Any]) -> tuple[Config, list[str]]:
        """把「全局沙箱 + 项目收紧项」算成本次调用用的配置与遮蔽清单。

        只可能有三种变化：沙箱模式更严（已被 `effective_policy` 过滤过）、
        断网、遮蔽清单变长。`allow_bash` / 工具集合在 setup 时就定了，不按项目改。
        """
        session_id = str(context.get("session_id") or "")
        policy = self._project_executor_policy(session_id)
        authz_off = self._authz_network_off(session_id)
        if not policy and not authz_off:
            return self._cfg, self._mask_paths
        cfg = self._cfg
        updates: dict[str, Any] = {}
        mode = policy.get("bash_sandbox")
        if mode in LINUX_SANDBOX_MODES:
            updates["bash_sandbox"] = mode
        network = policy.get("sandbox_network")
        if isinstance(network, bool):
            updates["sandbox_network"] = network
        if authz_off:
            updates["sandbox_network"] = False
        if updates:
            cfg = self._cfg.model_copy(update=updates)
        masks = list(self._mask_paths)
        for raw in policy.get("secret_masks") or []:
            text = str(raw)
            if text not in masks:
                masks.append(text)
        return cfg, masks

    def _authz_network_off(self, session_id: str) -> bool:
        """工作令牌的并集网络为 none 时，bash 本次强制断网。"""
        access = self._access() if self._access is not None and session_id else None
        if access is None:
            return False
        try:
            effective = access.effective(session_id)
        except Exception:  # noqa: BLE001 - 解析失败按最严处理
            return True
        if getattr(effective, "mode", "legacy") == "legacy":
            return False
        modes = [grants.network.mode for grants in getattr(effective, "grants", ())]
        return not any(mode == "any" for mode in modes)

    def _require_workspace_write(self, context: dict[str, Any], workspace: str) -> None:
        session_id = str(context.get("session_id") or "")
        access = self._access() if self._access is not None and session_id else None
        if access is None:
            return
        try:
            decision = access.check_path(
                session_id, Path(workspace), "write", workspace=workspace
            )
        except Exception as exc:  # noqa: BLE001 - 授权解析失败 fail-closed
            raise ToolError("permission_denied", f"授权服务不可用：{exc}") from exc
        if not decision.allowed:
            with contextlib.suppress(Exception):
                access.audit_decision(
                    session_id,
                    resource_type="path",
                    resource=str(Path(workspace)),
                    action="write",
                    decision=decision,
                )
            raise ToolError("permission_denied", decision.reason)

    def tools(self) -> list[ToolSpec]:
        return list(self._specs)

    @property
    def backend(self) -> ZgraphBackend | None:
        return self._backend

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        ctx = context if isinstance(context, dict) else {}
        workspace = _ctx_workspace(ctx)
        if name == "bash":
            self._require_workspace_write(ctx, workspace)
        if name == "apply_patch":
            # 补丁在内存里预检、整包落盘；zgraph 后端没有多文件补丁语义，
            # 所以这里走 Python 执行器（围栏仍是 WorkspaceFS，敏感路径照旧拒绝）。
            try:
                return _apply_patch(arguments, self._workspace_fs(ctx, workspace))
            except ToolError as exc:
                raise ValueError(f"[{exc.code}] {exc.message}") from exc
            except GatewayError as exc:
                raise ValueError(f"[{exc.code}] {exc.message}") from exc
        if self._backend is not None:
            try:
                result = await self._execute_via_backend(
                    name, arguments, workspace, context=ctx
                )
                # 读去重在后端路径上同样生效：事故里的重复读不分走哪条执行器。
                if name == "read":
                    return self._dedupe_read(ctx, arguments, result)
                return result
            except ToolError as exc:
                raise ValueError(f"[{exc.code}] {exc.message}") from exc
            except GatewayError as exc:
                # Python 侧围栏先命中（path_escape / sensitive / not_regular_file）时，
                # 对外形状必须与 Python 执行器一致，不能漏成裸 GatewayError。
                raise ValueError(f"[{exc.code}] {exc.message}") from exc
        # 项目级「可访问目录」：围栏是「工作区 + 项目额外授权的根」，其余规则不变。
        fs = self._workspace_fs(ctx, workspace)
        access = self._access() if self._access is not None else None
        try:
            if name == "read":
                return self._dedupe_read(ctx, arguments, _read(arguments, fs))
            if name == "glob":
                return _glob(arguments, fs)
            if name == "grep":
                return _grep(arguments, fs)
            if name == "write":
                return _write(arguments, fs)
            if name == "edit":
                return _edit(arguments, fs)
            if name == "bash":
                # 项目级覆盖可能收紧沙箱（bwrap/断网/多遮蔽）；没配就是全局值。
                self._require_workspace_write(ctx, workspace)
                bash_cfg, mask_paths = self._effective_sandbox(ctx)
                return await _bash(
                    arguments,
                    fs,
                    bash_cfg,
                    mask_paths,
                    self._optional_mask_paths,
                    self._env_overrides(str(ctx.get("session_id") or "")),
                )
            if name == "git_commit":
                self._require_workspace_write(ctx, workspace)
                return await _git_commit(arguments, fs)
            if name == "git_push":
                return await _git_push(
                    arguments,
                    fs,
                    access=access,
                    session_id=str(ctx.get("session_id") or ""),
                    allow_global_token=bool(getattr(access, "allow_global_git_token", False)),
                    allow_host_ssh=bool(getattr(access, "allow_host_ssh", False)),
                )
            if name == "git_sync":
                return await _git_sync(
                    arguments,
                    fs,
                    access=access,
                    session_id=str(ctx.get("session_id") or ""),
                    allow_global_token=bool(getattr(access, "allow_global_git_token", False)),
                )
        except ToolError as exc:
            raise ValueError(f"[{exc.code}] {exc.message}") from exc
        except GatewayError as exc:
            # WorkspaceFS 的围栏拒绝（path_escape / sensitive / not_regular_file）
            raise ValueError(f"[{exc.code}] {exc.message}") from exc
        raise KeyError(f"未知的代码工具：{name}")

    async def _execute_via_backend(
        self,
        name: str,
        arguments: dict[str, Any],
        workspace: str,
        *,
        context: dict[str, Any] | None = None,
    ) -> ToolResult:
        timeout = self._timeouts.get(name, 30.0)
        # write/edit 的 diff 由 Portico 侧计算（helper 不算 diff）：执行前后各读一次。
        old_text: str | None = None
        rel = str(arguments.get("path") or "")
        fs = self._workspace_fs(context or {}, workspace)
        # zgraph 后端只吃路径白名单，不执行 Python 侧的围栏与敏感判定；这里先解析一遍。
        # read/glob/grep 无条件做：后端不做敏感判定，没有工作令牌能力时若也跳过 Python 侧
        # 解析，额外授权目录里的 .env / id_rsa 就会被后端原样读出来（两条执行路径判据不一致）。
        # write/edit 在下面本来就无条件解析（读模式），工作令牌在场时再补一次写授权判定。
        access = self._access() if self._access is not None else None
        if name in ("read", "glob", "grep"):
            path_arg = str(arguments.get("path") or rel or ".")
            fs.resolve(path_arg)
        elif access is not None and name in ("write", "edit"):
            path_arg = str(arguments.get("path") or rel or ".")
            fs.resolve(path_arg, write=True)
        if name in ("write", "edit"):
            target = fs.resolve(rel)
            if target.is_file():
                with contextlib.suppress(Exception):
                    old_text = target.read_text(encoding="utf-8", errors="replace")
        # 项目级覆盖只影响 bash 的出网：文件工具走 jail，不受网络开关影响。
        # 额外授权目录则相反——只有文件工具用它，bash 另走沙箱挂载（见 _bash）。
        network: bool | None = None
        session_id = str((context or {}).get("session_id") or "")
        if name == "bash":
            policy = self._project_executor_policy(session_id)
            raw = policy.get("sandbox_network")
            network = raw if isinstance(raw, bool) else None
            if self._authz_network_off(session_id):
                network = False
        result = await self._backend.execute(
            name,
            arguments,
            workspace=workspace,
            timeout_s=timeout,
            allow_network=network,
            allow_paths=fs.extra_roots if name != "bash" else (),
            allow_write_paths=fs.extra_write_roots if name != "bash" else (),
        )
        if name in ("write", "edit"):
            with contextlib.suppress(Exception):
                new_text = fs.resolve(rel).read_text(encoding="utf-8", errors="replace")
                result.meta.update(_meta_diff(old_text or "", new_text, rel))
                result.meta.setdefault("path", rel)
        return result


class Plugin(PluginBase):
    """tools.code 插件：把六个代码工具交给 tool.runtime 的注册表。"""

    config_model = Config

    def __init__(self) -> None:
        self._provider: CodeTools | None = None

    async def setup(self, ctx: Any) -> None:
        agent = getattr(ctx.runtime.config, "agent", None)
        allow_bash = bool(ctx.config.allow_bash and getattr(agent, "allow_bash_sandbox", True))
        mode = getattr(agent, "bash_sandbox", "auto") or "auto"
        if mode not in LINUX_SANDBOX_MODES:
            mode = "auto"
        if (
            allow_bash
            and mode != "none"
            and sys.platform.startswith("linux")
            and find_bwrap(ctx.config.bwrap_bin) is None
        ):
            ctx.logger.warning(
                "Linux bash 沙箱需要 bubblewrap（bwrap），未找到：本次不提供 bash 工具。"
            )
            allow_bash = False
        effective_cfg = ctx.config.model_copy(
            update={
                "bash_sandbox": mode,
                "sandbox_network": bool(getattr(agent, "sandbox_network", True)),
            }
        )
        # 宿主敏感路径的遮蔽清单：从运行期配置推导（数据目录 + 配置目录 + ~/.ssh）。
        # 必须遮蔽的路径不存在 = 沙箱保证不了 → 不注册 bash（fail-closed），
        # 而不是「跳过」让遮蔽静默失效。
        kernel_config = getattr(ctx.runtime, "config", None)
        required_masks: list[str] = []
        optional_masks: list[str] = []
        if kernel_config is None:
            ctx.logger.warning("拿不到内核配置，无法推导沙箱遮蔽路径；本次不提供 bash 工具。")
            allow_bash = False
        else:
            required_paths, optional_paths = secret_mask_paths(kernel_config)
            required_masks = [str(path) for path in required_paths]
            optional_masks = [str(path) for path in optional_paths]
            missing = [path for path in required_masks if not Path(path).exists()]
            if missing and allow_bash:
                ctx.logger.warning(
                    "沙箱要遮蔽的路径不存在：%s；本次不提供 bash 工具。", "、".join(missing)
                )
                allow_bash = False
        backend: ZgraphBackend | None = None
        if ctx.config.use_zgraph:
            bin_path = resolve_helper_bin(
                ctx.config.zgraph_tool_bin or None,
                getattr(agent, "zgraph_tool_bin", "") or None,
                logger=ctx.logger,
            )
            if bin_path is None:
                ctx.logger.warning(
                    "use_zgraph=true 但找不到 zgraph-tool-exec，回退 Python 执行器。"
                    "构建：cargo build -p zgraph-tool-exec --release"
                )
            else:
                candidate = ZgraphBackend(
                    bin_path,
                    logger=ctx.logger,
                    expected_version=ctx.config.zgraph_version or None,
                    allow_bash=allow_bash,
                    allow_network=bool(getattr(agent, "sandbox_network", True)),
                )
                try:
                    await candidate.version()
                    listed = await candidate.list_tools()
                    backend = candidate
                    # 嵌套沙箱里 helper 不注册 bash：插件也不要把 bash 挂出来（避免必失败的调用）
                    if allow_bash and not any(item.get("name") == "builtin__bash" for item in listed):
                        ctx.logger.warning(
                            "zgraph-tool-exec 未注册 bash（嵌套沙箱或 allow_bash=false），本次不提供 bash 工具。"
                        )
                        allow_bash = False
                    ctx.logger.info("tools.code 使用 zgraph-tool-exec 后端：%s", bin_path)
                except ToolError as exc:
                    ctx.logger.warning("zgraph-tool-exec 探测失败（%s），回退 Python 执行器。", exc)
        self._provider = CodeTools(
            effective_cfg,
            allow_bash=allow_bash,
            mask_paths=required_masks,
            optional_mask_paths=optional_masks,
            logger=ctx.logger,
            backend=backend,
            # 项目级沙箱覆盖：现取能力（api.v1 提供），拿不到就全继承全局。
            project_policy=lambda: ctx.capabilities.get("project_policy"),
            # 工作令牌鉴权：同样现取，插件停用后回退旧行为。
            access=lambda: ctx.capabilities.get(ACCESS_CONTROL_CAPABILITY),
            # 项目共享环境：现取能力，拿不到就完全退回旧行为。
            project_env=lambda: ctx.capabilities.get("project_env"),
        )
        ctx.capabilities.provide(TOOL_PROVIDER_CAPABILITY, self._provider, priority=20)
        # 读去重的边界：新的一轮开始、或压缩把上文换掉之后，旧内容不能再算
        # 「已经在上下文里」——否则会拿一句引用骗模型。
        events = getattr(ctx, "events", None)
        if events is not None:

            def _reset_read_cache(name: str, payload: dict[str, Any]) -> None:
                del name, payload
                if self._provider is not None:
                    self._provider.reset_read_cache()

            for event in ("request.started", "context.compaction.end"):
                with contextlib.suppress(Exception):
                    events.subscribe(event, _reset_read_cache)

    async def teardown(self) -> None:
        self._provider = None


__all__ = ["CodeTools", "Config", "Plugin", "ZgraphBackend"]

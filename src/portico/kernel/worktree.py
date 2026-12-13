"""每会话一个 git worktree（ADE M2，见 docs/design/ade-design-v1.html §3.1）。

流程：会话绑定仓库时 `git worktree add <repo>/.ade/worktrees/<session> -b ade/<session>
[base_ref]`，工具与沙箱的 workspace 一律指向 worktree 路径；创建失败则降级为
目录工作区（`worktree_status='degraded'`，界面提示）。删除会话时 `worktree remove`
（未合并的提交先要求用户确认）。合并走主仓库的 `merge --no-ff`，合并前由界面展示
diff 统计并经用户确认。

实现是同步的（git 子进程），调用点用 `asyncio.to_thread` 包一层；
不碰任何会话存储——状态落库归 api.v1。
"""

from __future__ import annotations

import base64
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import Conflict, GatewayError, InvalidRequest, NotFound

#: 本地忽略（.git/info/exclude）：worktree 目录与 ADE 数据不进用户仓库的状态。
LOCAL_EXCLUDES = (".ade/",)

GIT_TIMEOUT_S = 60.0
#: 单文件 diff 返回上限：文件树里的 diff 视图，比工具卡 meta.diff 的 20k 宽一些。
DIFF_MAX_CHARS = 200_000
#: 未跟踪新文件合成 diff 时最多读这么多字节。
DIFF_FILE_MAX_BYTES = 1_048_576


class WorktreeError(GatewayError):
    code = "worktree_error"
    status = 400


class WorktreeConflict(Conflict):
    """仓库状态不允许该操作（未合并提交 / 脏工作区），需要用户确认。"""


@dataclass
class WorktreeInfo:
    repo: str
    worktree: str
    branch: str
    base_ref: str
    session_id: str


@dataclass
class WorktreeStatus:
    branch: str
    base_ref: str
    worktree: str
    status: str
    dirty: bool
    commits_ahead: int
    files: list[dict[str, Any]]  # {"path", "added", "removed"}：工作树相对 merge-base


class WorktreeService:
    """git worktree 的创建 / 状态 / 合并 / 删除。"""

    def __init__(self, *, worktrees_root: str = ".ade/worktrees", git_bin: str = "git") -> None:
        self._worktrees_root = worktrees_root
        self._git = git_bin

    # ---------- 底层 ----------

    def _run(
        self,
        *args: str,
        cwd: Path | str | None = None,
        check: bool = True,
        env: dict[str, str] | None = None,
    ) -> str:
        proc = subprocess.run(
            [self._git, *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            env=env,
        )
        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:2000]
            raise WorktreeError(f"git {' '.join(args[:2])} 失败：{detail}")
        return proc.stdout

    @staticmethod
    def is_git_repo(path: Path) -> bool:
        marker = path / ".git"
        return path.is_dir() and marker.exists()

    def _validate_repo(self, repo: Path) -> None:
        if not self.is_git_repo(repo):
            raise InvalidRequest(f"绑定的目录不是 git 仓库：{repo}")
        out = self._run("rev-parse", "--is-inside-work-tree", cwd=repo, check=False).strip()
        if out != "true":
            raise InvalidRequest(f"目录不是可用的 git 工作树：{repo}")

    # ---------- 创建 / 删除 ----------

    def create(self, *, repo: Path, session_id: str, base_ref: str | None = None) -> WorktreeInfo:
        """建 worktree 与分支 `ade/<session_id>`。失败抛 WorktreeError，调用方降级。"""
        self._validate_repo(repo)
        branch = f"ade/{session_id}"
        if base_ref:
            self._run("rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}", cwd=repo)
        path = repo / self._worktrees_root / session_id
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise WorktreeError(f"worktree 目录创建失败（{path.parent}）：{exc}") from exc
        # .ade/ 进本地忽略（.git/info/exclude 只影响本机，不改用户文件）
        exclude = repo / ".git" / "info" / "exclude"
        try:
            if exclude.exists():
                text = exclude.read_text(encoding="utf-8", errors="replace")
                if ".ade/" not in text:
                    with exclude.open("a", encoding="utf-8") as fh:
                        fh.write("\n# ADE worktrees（本地忽略）\n.ade/\n")
            else:
                exclude.parent.mkdir(parents=True, exist_ok=True)
                exclude.write_text("# ADE worktrees（本地忽略）\n.ade/\n", encoding="utf-8")
        except OSError:
            pass  # 忽略失败不影响 worktree 创建
        args = ["worktree", "add", "--no-track", "-b", branch, str(path)]
        if base_ref:
            args.append(base_ref)
        self._run(*args, cwd=repo)
        resolved_base = base_ref or self._run("rev-parse", "HEAD", cwd=repo).strip()
        return WorktreeInfo(
            repo=str(repo),
            worktree=str(path),
            branch=branch,
            base_ref=resolved_base,
            session_id=session_id,
        )

    def remove(self, *, repo: Path, session_id: str, force: bool = False) -> bool:
        """删除 worktree。分支保留（历史在分支上），除非 force 且分支已合并。"""
        self._validate_repo(repo)
        path = repo / self._worktrees_root / session_id
        if not path.exists():
            return False
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.append(str(path))
        self._run(*args, cwd=repo)
        return True

    def branch_is_merged(self, *, repo: Path, branch: str, base_ref: str) -> bool:
        """分支上没有 base_ref 之外的提交时视为已合并。"""
        out = self._run(
            "rev-list", "--count", f"{base_ref}..{branch}", cwd=repo, check=False
        ).strip()
        return out == "0"

    # ---------- 状态 ----------

    def status(self, *, repo: Path, session_id: str, branch: str, base_ref: str) -> WorktreeStatus:
        worktree = repo / self._worktrees_root / session_id
        if not worktree.exists():
            raise NotFound(f"会话 {session_id} 的 worktree 不存在")
        dirty = bool(self._run("status", "--porcelain", cwd=worktree, check=False).strip())
        ahead_out = self._run(
            "rev-list", "--count", f"{base_ref}..{branch}", cwd=worktree, check=False
        ).strip()
        # 与 merge-base 的工作树对比：既包含分支上的提交，也包含尚未提交、尚未
        # 提交的新文件——agent 刚写出的改动要立刻在右栏可见，不能等 commit。
        base = self._merge_base(repo, base_ref, branch)
        numstat = self._run("diff", "--numstat", base, cwd=worktree, check=False)
        files: dict[str, dict[str, Any]] = {}
        for line in numstat.strip().splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                added, removed, file_path = parts
                files[file_path] = {
                    "path": file_path,
                    "added": int(added) if added.isdigit() else 0,
                    "removed": int(removed) if removed.isdigit() else 0,
                }
        # `git diff` 不包含未跟踪文件，单独补上（gitignore 内的不算）。
        untracked = self._run(
            "ls-files", "--others", "--exclude-standard", cwd=worktree, check=False
        )
        for file_path in untracked.splitlines():
            file_path = file_path.strip()
            if not file_path or file_path in files:
                continue
            files[file_path] = {
                "path": file_path,
                "added": _count_lines(worktree / file_path),
                "removed": 0,
            }
        return WorktreeStatus(
            branch=branch,
            base_ref=base_ref,
            worktree=str(worktree),
            status="active",
            dirty=dirty,
            commits_ahead=int(ahead_out) if ahead_out.isdigit() else 0,
            files=[files[path] for path in sorted(files)],
        )

    def head_sha(self, worktree: Path) -> str:
        return self._run("rev-parse", "HEAD", cwd=worktree).strip()

    def diff_file(
        self,
        *,
        workspace: Path,
        path: str,
        repo: Path | None = None,
        branch: str | None = None,
        base_ref: str | None = None,
    ) -> dict[str, Any]:
        """返回单个文件的统一 diff（工作树相对基线，包含未提交与未跟踪改动）。

        `path` 必须是相对工作区的路径（由调用方先过 WorkspaceFS 围栏）。
        带 repo/branch/base_ref 的 worktree 会话用 merge-base 作基线，普通 git 工作区
        退回 HEAD；不是 git 仓库时抛 WorktreeError，由接口翻译成 400。
        """
        if not self.is_git_repo(workspace):
            raise WorktreeError("会话工作区不是 git 仓库，无法生成 diff")
        base = (base_ref or "HEAD").strip() or "HEAD"
        rev = "HEAD"
        if repo is not None and branch and base_ref:
            rev = self._merge_base(repo, base_ref, branch)
            base = base_ref
        diff = self._run(
            "diff",
            "--no-color",
            "--unified=3",
            rev,
            "--",
            path,
            cwd=workspace,
            check=False,
        )
        untracked = False
        if not diff.strip():
            listed = self._run(
                "ls-files",
                "--others",
                "--exclude-standard",
                "--",
                path,
                cwd=workspace,
                check=False,
            ).strip()
            if listed:
                untracked = True
                diff = self._untracked_diff(workspace / path, path)
        added = sum(
            1 for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")
        )
        removed = sum(
            1 for line in diff.splitlines() if line.startswith("-") and not line.startswith("---")
        )
        truncated = len(diff) > DIFF_MAX_CHARS
        if truncated:
            diff = diff[:DIFF_MAX_CHARS] + "\n…[diff 已截断]"
        return {
            "path": path,
            "base": base,
            "diff": diff,
            "added": added,
            "removed": removed,
            "untracked": untracked,
            "truncated": truncated,
        }

    def _untracked_diff(self, target: Path, path: str) -> str:
        """未跟踪文件不会出现在 git diff 里：按「全部新增」合成一段统一 diff。"""
        try:
            with target.open("rb") as handle:
                data = handle.read(DIFF_FILE_MAX_BYTES)
        except OSError:
            return ""
        if b"\0" in data[:8192]:
            return f"--- /dev/null\n+++ b/{path}\nBinary file"
        text = data.decode("utf-8", errors="replace")
        lines = text.splitlines()
        out = ["--- /dev/null", f"+++ b/{path}", f"@@ -0,0 +1,{len(lines)} @@"]
        out.extend(f"+{line}" for line in lines)
        if text and not text.endswith("\n"):
            out.append("\\ No newline at end of file")
        return "\n".join(out)

    def run_quality_gate(
        self,
        *,
        worktree: Path,
        commands: list[dict[str, Any]],
        default_timeout_s: float = 900.0,
    ) -> dict[str, Any]:
        """在 worktree 里顺序跑质量门命令；返回逐项结果与总是否通过。

        `commands` 留空表示不设门禁（直接通过）。命令在 worktree 根执行，
        超时按项中止并记为失败；输出只保留尾部，避免撑爆接口与事件流。
        """
        results: list[dict[str, Any]] = []
        if not commands:
            return {"passed": True, "results": []}
        if not worktree.is_dir():
            raise NotFound(f"worktree 不存在：{worktree}")
        for index, item in enumerate(commands):
            name = str(item.get("name") or f"check-{index + 1}")
            command = str(item.get("command") or "").strip()
            if not command:
                results.append(
                    {"name": name, "command": "", "passed": False, "exit_code": None, "timed_out": False, "duration_ms": 0, "output": "命令为空"}
                )
                continue
            timeout = float(item.get("timeout_s") or default_timeout_s)
            started = time.monotonic()
            timed_out = False
            try:
                proc = subprocess.run(
                    command,
                    shell=True,
                    cwd=str(worktree),
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    # 质量门是「测试命令」，不是服务进程：绝不能继承网关的鉴权密码/
                    # 发布令牌（否则 pytest 会认为 auth 开启，全部 API 测试 401）。
                    env=_gate_env(),
                )
                exit_code: int | None = proc.returncode
                output = (proc.stdout or "") + (proc.stderr or "")
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                exit_code = None
                stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
                output = stdout + stderr + f"\n[超时] 命令超过 {timeout:g} 秒已中止。"
            except OSError as exc:
                timed_out = False
                exit_code = None
                output = f"无法执行：{exc}"
            duration_ms = int((time.monotonic() - started) * 1000)
            passed = (exit_code == 0) and not timed_out
            results.append(
                {
                    "name": name,
                    "command": command,
                    "passed": passed,
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                    "duration_ms": duration_ms,
                    "output": _tail(output, 4000),
                }
            )
        return {"passed": all(item["passed"] for item in results), "results": results}

    def worktree_is_dirty(self, worktree: Path) -> bool:
        """工作树是否有未提交改动（含未跟踪、非 ignore）。"""
        return bool(
            self._run("status", "--porcelain", cwd=worktree, check=False).strip()
        )

    def _merge_base(self, repo: Path, base_ref: str, branch: str) -> str:
        out = self._run("merge-base", base_ref, branch, cwd=repo, check=False).strip()
        return out or base_ref

    # ---------- 合并 ----------

    def current_branch(self, repo: Path) -> str:
        return self._run("rev-parse", "--abbrev-ref", "HEAD", cwd=repo).strip()

    def repo_is_clean(self, repo: Path) -> bool:
        return not self._run("status", "--porcelain", cwd=repo, check=False).strip()

    def merge(self, *, repo: Path, branch: str) -> dict[str, Any]:
        """把 `ade/<session>` 合进主仓库当前分支（--no-ff）。

        护栏（设计 §3.7）：主仓库必须干净；不自动 push；合并信息固定为
        「Merge <branch>」以便追溯。
        """
        self._validate_repo(repo)
        target = self.current_branch(repo)
        if not self.repo_is_clean(repo):
            raise WorktreeConflict(f"主仓库有未提交的改动（{target}），先提交或暂存再合并。")
        self._run(
            "merge",
            "--no-ff",
            branch,
            "-m",
            f"Merge {branch} into {target}",
            cwd=repo,
        )
        summary = self._run("show", "--stat", "--oneline", "HEAD", cwd=repo, check=False)
        return {"target": target, "branch": branch, "summary": summary.strip()[:2000]}

    # ---------- 发布：push / tag ----------

    def push(self, *, repo: Path, refspec: str, remote: str = "origin") -> dict[str, Any]:
        """把 refspec 推到远端；GitHub HTTPS 用 PORTICO_GIT_TOKEN 鉴权。

        与 agent 的 `git_push` 工具同一条约束：令牌只发给 github.com，
        remote 被改成别的域名时拒绝推送，避免 PAT 泄露。
        """
        self._validate_repo(repo)
        url = self._run("remote", "get-url", remote, cwd=repo, check=False).strip()
        if not url:
            raise WorktreeError(f"没有配置远端 {remote}，无法推送")
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/bin/false",
        }
        if url.startswith(("http://", "https://")):
            if not re.fullmatch(r"https://github\.com/[^/]+/[^/]+(?:\.git)?", url):
                raise WorktreeError("只支持 github.com 的 HTTPS remote 推送")
            token = os.environ.get("PORTICO_GIT_TOKEN", "").strip()
            if not token:
                raise WorktreeError("未配置 PORTICO_GIT_TOKEN，无法推送；请在部署端 .env 中设置")
            auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "http.extraHeader"
            env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {auth}"
        proc = subprocess.run(
            [self._git, "push", remote, refspec],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:1000]
            raise WorktreeError(f"git push 失败：{detail}")
        return {
            "remote": remote,
            "refspec": refspec,
            "output": ((proc.stdout or "") + (proc.stderr or "")).strip()[:2000],
        }

    def next_release_tag(self, *, repo: Path, prefix: str = "v") -> str:
        """下一个 patch 版本号；先 fetch 远端 tag，避免基于陈旧列表重复打 tag。"""
        env = None
        url = self._run("remote", "get-url", "origin", cwd=repo, check=False).strip()
        token = os.environ.get("PORTICO_GIT_TOKEN", "").strip()
        if url.startswith("https://github.com/") and token:
            auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            env = {
                **os.environ,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_ASKPASS": "/bin/false",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {auth}",
            }
        self._run("fetch", "--tags", "--quiet", "origin", cwd=repo, check=False, env=env)
        out = self._run("tag", "--list", f"{prefix}*", "--sort=-v:refname", cwd=repo, check=False)
        best = (0, 0, 0)
        for line in out.splitlines():
            matched = re.fullmatch(
                rf"{re.escape(prefix)}(\d+)\.(\d+)\.(\d+)", line.strip()
            )
            if matched:
                best = max(best, tuple(int(part) for part in matched.groups()))
        major, minor, patch = best
        return f"{prefix}{major}.{minor}.{patch + 1}"

    def create_tag(self, *, repo: Path, tag: str, message: str) -> None:
        """在 HEAD 上创建 annotated tag（发布镜像的 CI 由 tag 触发）。"""
        self._run("tag", "-a", tag, "-m", message, "HEAD", cwd=repo)


#: 质量门命令不该继承的网关运行态变量：鉴权密码会让测试全部 401，
#: 发布令牌也不该出现在任意测试命令的环境里。
_GATE_ENV_DENY = ("PORTICO_AUTH_PASSWORD", "PORTICO_GIT_TOKEN")


def _gate_env() -> dict[str, str]:
    """给质量门命令的干净环境：去掉鉴权密码与发布令牌。"""
    env = {key: value for key, value in os.environ.items() if key not in _GATE_ENV_DENY}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _tail(text: str, limit: int) -> str:
    """质量门输出只留尾部：失败信息通常在最后几行。"""
    text = text.strip()
    if len(text) <= limit:
        return text
    return "…[输出已截断]…\n" + text[-limit:]


#: 统计新文件行数时最多读这么多字节；更大的文件只按已读部分计。
_LINE_COUNT_LIMIT = 4 * 1024 * 1024


def _count_lines(path: Path) -> int:
    """新文件的行数：二进制文件按 0 计，避免把图片当成上万行改动。"""
    try:
        with path.open("rb") as handle:
            data = handle.read(_LINE_COUNT_LIMIT)
    except OSError:
        return 0
    if not data or b"\x00" in data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)

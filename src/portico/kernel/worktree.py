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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import Conflict, GatewayError, InvalidRequest, NotFound
from .git_identity import git_identity_args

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
    #: 合并/对比的目标分支（主仓库当前分支），用于界面提示「已合并到 X」。
    target: str = "main"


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
            # core.quotePath=false：git 默认把非 ASCII 路径加引号并转义成八进制
            # （"doc/\345\206\213..."）。界面拿到这种路径就跟磁盘上的真路径对不上，
            # 按它查 diff 只会得到空白（线上真实案例：中文文件名的改动一个都看不到）。
            # 关掉它，输出就是原样的 UTF-8。
            [self._git, "-c", "core.quotePath=false", *args],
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
        """分支上没有主分支之外的提交时视为已合并（删除守卫用：没有可丢的提交）。

        基线取主仓库**当前**分支而不是 `base_ref`：`base_ref` 是会话创建时的
        快照，ship 一次之后它仍停在旧 main 上，拿它算差集会把上一轮已发布的
        提交又当成「未合并」。

        分支已被删除/引用读不出来时按「未合并」处理：删除守卫宁可多要一次
        confirm，也不要静默丢掉查不到的历史。
        """
        try:
            return self.commits_ahead(repo=repo, branch=branch, base_ref=base_ref) == 0
        except WorktreeError:
            return False

    def commits_ahead(self, *, repo: Path, branch: str, base_ref: str) -> int:
        """分支相对主仓库当前分支领先的提交数（0 表示没有待合并的提交）。"""
        target = self._target_ref(repo, base_ref)
        out = self._run("rev-list", "--count", f"{target}..{branch}", cwd=repo, check=False).strip()
        if not out.isdigit():
            raise WorktreeError(f"无法判定分支 {branch} 相对 {target} 的提交数")
        return int(out)

    def worktree_state(
        self, *, repo: Path, branch: str, base_ref: str, cached: str | None = None
    ) -> str:
        """只按 git 历史判定 `active` / `merged`（不算 diff，供准入判断与状态回写）。

        判据是「分支此刻有没有主分支之外的提交」：

        - 有 → `active`：可以（再次）ship，上一轮已发布的提交不算在内；
        - 没有 → 只有确实合并过（`cached == 'merged'`）才算 `merged`，否则是刚建好
          还没提交的 `active` worktree。

        `merged` 因此是随 git 变化的实时结论，会话记录里的 `worktree_status`
        只是它的缓存快照：同一会话 ship 之后继续开发会产生新提交，这里就会
        重新返回 `active`。
        """
        ahead = self.commits_ahead(repo=repo, branch=branch, base_ref=base_ref)
        if ahead > 0:
            return "active"
        return "merged" if cached == "merged" else "active"

    def _target_ref(self, repo: Path, base_ref: str | None = None) -> str:
        """合并/对比的目标引用：主仓库当前分支；detached HEAD（如 CI）退回 base_ref。"""
        name = self._run("rev-parse", "--abbrev-ref", "HEAD", cwd=repo, check=False).strip()
        if name and name != "HEAD":
            return name
        return (base_ref or "HEAD").strip() or "HEAD"

    # ---------- 状态 ----------

    def status(
        self,
        *,
        repo: Path,
        session_id: str,
        branch: str,
        base_ref: str,
        cached_status: str | None = None,
    ) -> WorktreeStatus:
        worktree = repo / self._worktrees_root / session_id
        if not worktree.exists():
            raise NotFound(f"会话 {session_id} 的 worktree 不存在")
        dirty = bool(self._run("status", "--porcelain", cwd=worktree, check=False).strip())
        target = self._target_ref(repo, base_ref)
        ahead_out = self._run(
            "rev-list", "--count", f"{target}..{branch}", cwd=worktree, check=False
        ).strip()
        ahead = int(ahead_out) if ahead_out.isdigit() else 0
        # 「没有待合并的提交」只有在确实合并过时才显示成 merged；刚建好的 worktree
        # 同样是 0 个提交，仍然算 active。
        state = self.worktree_state(
            repo=repo, branch=branch, base_ref=base_ref, cached=cached_status
        )
        merged = state == "merged"
        # 未合并：与 merge-base(main, branch) 的工作树对比（含本轮提交 + 未提交改动 +
        # 未跟踪文件）；已合并：只展示尚未提交的改动，合并过的内容不再算「有修改」。
        # 用「主分支」而不是 base_ref 做基线，第二轮开发才不会把上一轮已发布的改动
        # 重复算进变更列表。
        base = "HEAD" if merged else self._merge_base(repo, target, branch)
        numstat = self._run("diff", "--numstat", "-z", base, cwd=worktree, check=False)
        files: dict[str, dict[str, Any]] = {}
        for added, removed, file_path in _numstat_entries(numstat):
            files[file_path] = {
                "path": file_path,
                "added": int(added) if added.isdigit() else 0,
                "removed": int(removed) if removed.isdigit() else 0,
            }
        # `git diff` 不包含未跟踪文件，单独补上（gitignore 内的不算）。
        untracked = self._run(
            "ls-files", "--others", "--exclude-standard", "-z", cwd=worktree, check=False
        )
        for file_path in untracked.split("\0"):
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
            status=state,
            dirty=dirty,
            commits_ahead=ahead,
            files=[files[path] for path in sorted(files)],
            target=target,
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
        带 repo/branch/base_ref 的 worktree 会话用 merge-base(主分支, 分支) 作基线，
        普通 git 工作区退回 HEAD；不是 git 仓库时抛 WorktreeError，由接口翻译成 400。

        基线取主仓库当前分支而非 `base_ref`：后者是会话创建时的快照，ship 之后
        仍停在旧 main 上，拿它算 diff 会把上一轮已发布的改动重复列成「本次修改」。
        """
        if not self.is_git_repo(workspace):
            raise WorktreeError("会话工作区不是 git 仓库，无法生成 diff")
        base = (base_ref or "HEAD").strip() or "HEAD"
        rev = "HEAD"
        if repo is not None and branch:
            target = self._target_ref(repo, base_ref)
            rev = self._merge_base(repo, target, branch)
            base = target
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

    def _merge_base(self, repo: Path, base_ref: str, branch: str) -> str:
        out = self._run("merge-base", base_ref, branch, cwd=repo, check=False).strip()
        return out or base_ref

    # ---------- 合并 ----------

    def current_branch(self, repo: Path) -> str:
        return self._run("rev-parse", "--abbrev-ref", "HEAD", cwd=repo).strip()

    def rev_parse(self, *, repo: Path, ref: str) -> str:
        """读一个 ref 的 commit sha；不存在或解析失败返回空串。

        发布工具用它核对「main HEAD 是否已经推到 origin」——不抛异常，
        由调用方决定缺 ref 时该报什么错。
        """
        return self._run("rev-parse", "--verify", "--quiet", ref, cwd=repo, check=False).strip()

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
        # --no-ff 一定会产生提交：宿主原生部署下服务账号没有 ~/.gitconfig，
        # 不内联补身份就报 Author identity unknown。只在缺身份时才有这两个 `-c`。
        identity = git_identity_args(cwd=str(repo), git_bin=self._git, base_env=dict(os.environ))
        self._run(
            *identity,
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
        """在 HEAD 上创建 annotated tag（发布镜像的 CI 由 tag 触发）。

        annotated tag 会记下打标签的人，所以同样需要身份：宿主原生部署下服务账号
        没有 `~/.gitconfig`，不内联补就报 Committer identity unknown。
        """
        identity = git_identity_args(cwd=str(repo), git_bin=self._git, base_env=dict(os.environ))
        self._run(*identity, "tag", "-a", tag, "-m", message, "HEAD", cwd=repo)

    def delete_tag(self, *, repo: Path, tag: str) -> None:
        """删除本地 tag；tag 推送失败时用于回滚，下次重试仍打同一个版本号。"""
        self._run("tag", "-d", tag, cwd=repo)


#: 统计新文件行数时最多读这么多字节；更大的文件只按已读部分计。
_LINE_COUNT_LIMIT = 4 * 1024 * 1024


def _numstat_entries(numstat: str) -> list[tuple[str, str, str]]:
    """`git diff --numstat -z` 的输出 → (added, removed, path) 列表。

    用 ``-z`` 是为了让路径原样出来：默认格式会给非 ASCII 路径加引号并转义成
    八进制（``"doc/\\345\\206\\213..."``），界面拿它跟磁盘上的真路径对不上。
    ``-z`` 用 NUL 分隔，路径不加引号、不转义。

    重命名/复制时表头只有两列（没有路径），两个路径紧跟在后面：旧路径、新路径。
    """
    fields = numstat.split("\0")
    entries: list[tuple[str, str, str]] = []
    index = 0
    while index < len(fields):
        head = fields[index]
        index += 1
        if not head:
            continue
        parts = head.split("\t")
        if len(parts) == 3:
            added, removed, file_path = parts
        elif len(parts) == 2:
            added, removed = parts
            old_path = fields[index] if index < len(fields) else ""
            new_path = fields[index + 1] if index + 1 < len(fields) else ""
            index += 2
            file_path = new_path or old_path
        else:
            continue
        entries.append((added, removed, file_path))
    return entries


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

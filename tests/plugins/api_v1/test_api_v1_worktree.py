"""契约测试：每会话一个 git worktree（ADE M2）。

- 内核 `WorktreeService`：创建 / 状态 / 合并 / 删除 / 分支合并判定；
- api.v1 端到端：建会话自动开 worktree、GET worktree 状态、POST ship（不推送）、
  删除未合并分支要确认、创建失败降级为目录工作区。

合并护栏（主仓库脏则 409）与「不自动 push」按设计 §3.7。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.worktree import WorktreeError, WorktreeService

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"


def git(*args: str, cwd: Path | None = None, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=check,
    )
    return proc.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git("init", "-q", "-b", "main", str(path))
    (path / "README.md").write_text("# demo\n", encoding="utf-8")
    git("add", ".", cwd=path)
    git("commit", "-qm", "init", cwd=path)
    return path


# ---------- WorktreeService ----------


def test_create_makes_worktree_and_branch(repo: Path):
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_abc", base_ref=None)
    assert Path(info.worktree).is_dir()
    assert info.branch == "ade/sess_abc"
    branch_list = git("branch", "--list", "ade/sess_abc", cwd=repo)
    assert "ade/sess_abc" in branch_list
    # .ade/ 进本地忽略，主仓库状态保持干净
    assert git("status", "--porcelain", cwd=repo) == ""


def test_create_with_base_ref(repo: Path):
    git("commit", "--allow-empty", "-qm", "second", cwd=repo)
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_b", base_ref="main~1")
    head = git("rev-parse", "HEAD", cwd=Path(info.worktree)).strip()
    assert head == git("rev-parse", "main~1", cwd=repo).strip()


def test_create_bad_base_ref_raises(repo: Path):
    svc = WorktreeService()
    with pytest.raises(WorktreeError):
        svc.create(repo=repo, session_id="sess_c", base_ref="no-such-ref")


def test_status_reports_changes(repo: Path):
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_d")
    worktree = Path(info.worktree)
    (worktree / "new.py").write_text("print('x')\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "add new.py", cwd=worktree)
    status = svc.status(repo=repo, session_id="sess_d", branch=info.branch, base_ref=info.base_ref)
    assert status.commits_ahead == 1
    assert status.dirty is False
    assert [f["path"] for f in status.files] == ["new.py"]
    assert status.files[0]["added"] == 1
    # 未提交的改动算脏
    (worktree / "t.txt").write_text("wip\n", encoding="utf-8")
    status = svc.status(repo=repo, session_id="sess_d", branch=info.branch, base_ref=info.base_ref)
    assert status.dirty is True
    # 新文件还没 commit 也要出现在变更列表里
    assert "t.txt" in [f["path"] for f in status.files]


def test_status_includes_uncommitted_and_untracked_changes(repo: Path):
    """对话刚写出的文件（未 commit / 未 add）在右栏 Worktree 立即可见。"""
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_w")
    worktree = Path(info.worktree)
    (worktree / "README.md").write_text("# demo\n\nmore\n", encoding="utf-8")
    (worktree / "new.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
    (worktree / "notes").mkdir()
    (worktree / "notes" / "todo.md").write_text("- one", encoding="utf-8")

    status = svc.status(repo=repo, session_id="sess_w", branch=info.branch, base_ref=info.base_ref)
    assert status.commits_ahead == 0
    assert status.dirty is True
    by_path = {f["path"]: f for f in status.files}
    assert set(by_path) == {"README.md", "new.py", "notes/todo.md"}
    assert by_path["README.md"]["added"] >= 1
    assert by_path["new.py"] == {"path": "new.py", "added": 2, "removed": 0}
    assert by_path["notes/todo.md"] == {"path": "notes/todo.md", "added": 1, "removed": 0}
    # 文件列表稳定按路径排序，前端合计不抖动
    assert [f["path"] for f in status.files] == sorted(by_path)


def test_status_paths_are_raw_not_git_quoted(repo: Path):
    """中文文件名的改动要原样列出来。

    git 默认把非 ASCII 路径加引号并转义成八进制（"doc/\\345\\206\\213..."），
    界面拿到这种路径就跟磁盘上的真路径对不上：按它查 diff 只会得到空白
    （线上真实案例：zos 项目的会话里四个中文文件名的改动一个都看不到）。
    """
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_cn")
    worktree = Path(info.worktree)
    doc = worktree / "doc"
    doc.mkdir()
    (doc / "内核架构重构设计方案.html").write_text("<p>初稿</p>\n", encoding="utf-8")
    (doc / "未跟踪的说明.md").write_text("一行\n两行\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "写设计文档", cwd=worktree)

    status = svc.status(repo=repo, session_id="sess_cn", branch=info.branch, base_ref=info.base_ref)
    by_path = {f["path"]: f for f in status.files}
    # 路径是原样的中文，不是 git 转义过的形式。
    assert set(by_path) == {"doc/内核架构重构设计方案.html", "doc/未跟踪的说明.md"}
    for path in by_path:
        assert not path.startswith('"')
        assert "\\3" not in path
    assert by_path["doc/内核架构重构设计方案.html"]["added"] == 1
    # 未跟踪文件按真实行数计（转义路径读不到文件时这里会是 0）。
    assert by_path["doc/未跟踪的说明.md"]["added"] == 2


def test_diff_file_for_non_ascii_path(repo: Path):
    """按中文路径查 diff 要拿得到内容：转义过的路径查出来是空白。"""
    (repo / "任务管理模块详细设计.html").write_text("<p>一</p>\n", encoding="utf-8")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "写任务文档", cwd=repo)

    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_cn_diff")
    worktree = Path(info.worktree)
    (worktree / "任务管理模块详细设计.html").write_text("<p>二</p>\n", encoding="utf-8")

    data = svc.diff_file(
        workspace=worktree,
        path="任务管理模块详细设计.html",
        repo=repo,
        branch=info.branch,
        base_ref=info.base_ref,
    )
    assert data["diff"]
    assert data["added"] == 1 and data["removed"] == 1
    # diff 头里的路径也是原样的中文，不是八进制转义（core.quotePath 关掉了）。
    assert "任务管理模块详细设计.html" in data["diff"]


def test_merge_no_ff_and_branch_retained(repo: Path):
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_e")
    worktree = Path(info.worktree)
    (worktree / "feature.txt").write_text("feat\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "feature", cwd=worktree)
    result = svc.merge(repo=repo, branch=info.branch)
    assert result["target"] == "main"
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "feat\n"
    # --no-ff：合并提交存在
    log = git("log", "--oneline", cwd=repo)
    assert f"Merge {info.branch} into main" in log
    # 分支保留
    assert "ade/sess_e" in git("branch", "--list", "ade/sess_e", cwd=repo)


def test_merge_refuses_dirty_main(repo: Path):
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_f")
    (Path(info.worktree) / "f.txt").write_text("x\n", encoding="utf-8")
    git("add", ".", cwd=Path(info.worktree))
    git("commit", "-qm", "f", cwd=Path(info.worktree))
    (repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    from portico.kernel.worktree import WorktreeConflict

    with pytest.raises(WorktreeConflict):
        svc.merge(repo=repo, branch=info.branch)


def test_branch_is_merged(repo: Path):
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_g")
    assert svc.branch_is_merged(repo=repo, branch=info.branch, base_ref=info.base_ref) is True
    (Path(info.worktree) / "g.txt").write_text("g\n", encoding="utf-8")
    git("add", ".", cwd=Path(info.worktree))
    git("commit", "-qm", "g", cwd=Path(info.worktree))
    assert svc.branch_is_merged(repo=repo, branch=info.branch, base_ref=info.base_ref) is False


def test_state_follows_git_after_merge_then_new_commit(repo: Path):
    """ship 过一轮后本地又提交：状态必须回到 active（回归：曾永久停在 merged）。

    `base_ref` 是会话创建时的快照，合并后它仍指向旧 main；拿它算「已合并」会把
    上一轮已发布的提交当成新提交，或者反过来把新一轮的提交当成已合并。
    """
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_round2")
    worktree = Path(info.worktree)

    # 刚建好、还没提交：0 个待合并提交，但仍是 active（没合并过）
    assert svc.worktree_state(
        repo=repo, branch=info.branch, base_ref=info.base_ref, cached="active"
    ) == "active"

    (worktree / "first.txt").write_text("one\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "first", cwd=worktree)
    assert svc.worktree_state(
        repo=repo, branch=info.branch, base_ref=info.base_ref, cached="active"
    ) == "active"
    assert svc.commits_ahead(repo=repo, branch=info.branch, base_ref=info.base_ref) == 1

    svc.merge(repo=repo, branch=info.branch)
    assert svc.worktree_state(
        repo=repo, branch=info.branch, base_ref=info.base_ref, cached="merged"
    ) == "merged"
    assert svc.branch_is_merged(repo=repo, branch=info.branch, base_ref=info.base_ref) is True

    # 第二轮开发：同一 worktree 里新提交 → 缓存虽是 merged，git 说又有新提交
    (worktree / "second.txt").write_text("two\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "second", cwd=worktree)
    assert svc.worktree_state(
        repo=repo, branch=info.branch, base_ref=info.base_ref, cached="merged"
    ) == "active"
    assert svc.commits_ahead(repo=repo, branch=info.branch, base_ref=info.base_ref) == 1

    status = svc.status(
        repo=repo,
        session_id="sess_round2",
        branch=info.branch,
        base_ref=info.base_ref,
        cached_status="merged",
    )
    assert status.status == "active"
    assert status.commits_ahead == 1
    assert status.target == "main"
    # 只有第二轮的文件算待合并，第一轮已发布的不再重复出现
    assert [f["path"] for f in status.files] == ["second.txt"]


def test_status_merged_only_counts_uncommitted_changes(repo: Path):
    """已合并且没有新提交时：diff 基线退回 HEAD，只列未提交改动。"""
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_clean")
    worktree = Path(info.worktree)
    (worktree / "a.txt").write_text("a\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "a", cwd=worktree)
    svc.merge(repo=repo, branch=info.branch)

    status = svc.status(
        repo=repo,
        session_id="sess_clean",
        branch=info.branch,
        base_ref=info.base_ref,
        cached_status="merged",
    )
    assert status.status == "merged"
    assert status.files == []

    (worktree / "a.txt").write_text("a\nb\n", encoding="utf-8")
    status = svc.status(
        repo=repo,
        session_id="sess_clean",
        branch=info.branch,
        base_ref=info.base_ref,
        cached_status="merged",
    )
    assert status.status == "merged"
    assert [f["path"] for f in status.files] == ["a.txt"]


def test_remove(repo: Path):
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_h")
    assert svc.remove(repo=repo, session_id="sess_h") is True
    assert not Path(info.worktree).exists()
    assert svc.remove(repo=repo, session_id="sess_h") is False


# ---------- api.v1 端到端 ----------


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    harness.register_fakes()
    code_root = tmp_path / "code"
    code_root.mkdir()
    harness.kernel.config.agent.allowed_roots = [str(code_root)]
    harness.kernel.config.agent.default_workspace = str(code_root)
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, code_root
    await harness.stop()


async def _repo_under(code_root: Path, name: str) -> Path:
    repo = code_root / name
    repo.mkdir()
    git("init", "-q", "-b", "main", str(repo))
    (repo / "README.md").write_text("# r\n", encoding="utf-8")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "init", cwd=repo)
    return repo


async def test_session_lifecycle_with_worktree(client):
    http, code_root = client
    repo = await _repo_under(code_root, "lifecycle")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    assert session["worktree_status"] == "active"
    worktree = Path(session["workspace"])
    assert worktree.is_dir()

    # 状态接口
    status = (await http.get(f"/api/v1/sessions/{session['id']}/worktree")).json()
    assert status["branch"] == session["branch"]
    assert status["commits_ahead"] == 0
    assert status["dirty"] is False

    # 还没 commit 的新文件也要出现在变更列表（对话刚写出的文件立刻可见）
    (worktree / "draft.txt").write_text("draft\n", encoding="utf-8")
    status = (await http.get(f"/api/v1/sessions/{session['id']}/worktree")).json()
    assert [f["path"] for f in status["files"]] == ["draft.txt"]
    assert status["files"][0]["added"] == 1
    assert status["dirty"] is True
    (worktree / "draft.txt").unlink()

    # 在 worktree 里提交一个改动
    (worktree / "feature.txt").write_text("feat\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "feature", cwd=worktree)
    status = (await http.get(f"/api/v1/sessions/{session['id']}/worktree")).json()
    assert status["commits_ahead"] == 1
    assert [f["path"] for f in status["files"]] == ["feature.txt"]

    # 发布：主仓库出现 feature.txt，状态转为 merged（本地 bare 仓库没有 origin，故不推送）
    ship = (
        await http.post(
            f"/api/v1/sessions/{session['id']}/ship", json={"push": False, "tag": False}
        )
    ).json()
    assert ship["merge"]["target"] == "main"
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "feat\n"
    detail = (await http.get(f"/api/v1/sessions/{session['id']}")).json()
    assert detail["worktree_status"] == "merged"
    # 已合并后状态接口仍可用，且不再把已合并的提交算成「有修改」
    status = (await http.get(f"/api/v1/sessions/{session['id']}/worktree")).json()
    assert status["status"] == "merged"
    assert status["commits_ahead"] == 0
    assert status["files"] == []

    # 合并后删除会话不再需要确认
    resp = await http.delete(f"/api/v1/sessions/{session['id']}")
    assert resp.status_code == 204


async def test_worktree_status_and_diff_with_non_ascii_path(client):
    """右栏 Worktree 的变更文件：中文路径要原样返回，按它查 diff 要有内容。

    这条链路就是界面上「改了哪些文件 → 点开看 diff」的那条：
    路径被 git 转义过时，列表里的名字是乱码，点开 diff 是空白。
    """
    http, code_root = client
    repo = await _repo_under(code_root, "nonascii")
    (repo / "doc").mkdir()
    (repo / "doc" / "内存管理模块详细设计.html").write_text("<p>一</p>\n", encoding="utf-8")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "写内存文档", cwd=repo)

    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "doc" / "内存管理模块详细设计.html").write_text("<p>二</p>\n", encoding="utf-8")

    status = (await http.get(f"/api/v1/sessions/{session['id']}/worktree")).json()
    paths = [f["path"] for f in status["files"]]
    assert paths == ["doc/内存管理模块详细设计.html"]

    diff = (
        await http.get(
            f"/api/v1/sessions/{session['id']}/diff",
            params={"path": paths[0]},
        )
    ).json()
    assert diff["diff"]
    assert diff["added"] == 1 and diff["removed"] == 1


async def test_delete_unmerged_requires_confirm(client):
    http, code_root = client
    repo = await _repo_under(code_root, "unmerged")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "wip.txt").write_text("wip\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "wip", cwd=worktree)

    resp = await http.delete(f"/api/v1/sessions/{session['id']}")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "conflict"

    # 确认后删除：worktree 移除，分支保留在主仓库
    resp = await http.delete(f"/api/v1/sessions/{session['id']}?confirm=true")
    assert resp.status_code == 204
    assert not worktree.exists()
    assert "ade/" + session["id"] in git("branch", "--list", cwd=repo)


async def test_worktree_degrades_on_failure(client):
    """worktree 创建失败（.ade/worktrees 被占成文件）→ 会话降级为目录工作区。"""
    http, code_root = client
    repo = await _repo_under(code_root, "degrade")
    (repo / ".ade").mkdir()
    (repo / ".ade" / "worktrees").write_text("not a dir\n", encoding="utf-8")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    assert session["worktree_status"] == "degraded"
    assert session["workspace"] == str(repo)
    assert session["branch"] is None


async def test_worktree_status_404_for_plain_session(client, tmp_path: Path):
    http, code_root = client
    plain = code_root / "plain"
    plain.mkdir()
    session = (await http.post("/api/v1/sessions", json={"workspace": str(plain)})).json()
    assert session["worktree_status"] == "none"
    resp = await http.get(f"/api/v1/sessions/{session['id']}/worktree")
    assert resp.status_code == 409
    resp = await http.post(f"/api/v1/sessions/{session['id']}/ship", json={})
    assert resp.status_code == 409

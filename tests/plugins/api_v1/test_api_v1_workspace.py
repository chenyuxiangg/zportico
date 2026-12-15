"""契约测试：api.v1 的工作区面（ADE M1-a）。

`GET /workspaces` 列出允许的工作区；`POST /sessions` 校验 workspace/repo
必须落在 `agent.allowed_roots` 内。工具与文件接口只认会话记录里的规范化路径。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"


def make_repo(path: Path) -> Path:
    """真实 git 仓库（带一次空提交），worktree 创建才不会降级。"""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.email=t@example.com",
            "-c",
            "user.name=t",
            "commit",
            "--allow-empty",
            "-qm",
            "init",
        ],
        check=True,
    )
    return path


@pytest.fixture
def code_root(tmp_path: Path) -> Path:
    root = tmp_path / "code"
    root.mkdir()
    return root


@pytest.fixture
def demo_repo(code_root: Path) -> Path:
    return make_repo(code_root / "demo")


@pytest.fixture
async def client(make_harness, code_root: Path):
    harness = make_harness()
    harness.kernel.config.agent.allowed_roots = [str(code_root)]
    harness.kernel.config.agent.default_workspace = str(code_root)
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def test_workspaces_lists_roots_and_children(client, code_root: Path, demo_repo: Path):
    http, _ = client
    resp = await http.get("/api/v1/workspaces")
    assert resp.status_code == 200
    data = resp.json()
    assert data["default"] == str(code_root)
    assert len(data["items"]) == 1
    root = data["items"][0]
    assert root["path"] == str(code_root)
    names = {child["name"]: child for child in root["children"]}
    assert "demo" in names
    assert names["demo"]["is_repo"] is True


async def test_workspaces_hidden_and_sensitive_dirs_skipped(client, code_root: Path):
    http, _ = client
    (code_root / "node_modules").mkdir()
    (code_root / ".git").mkdir()
    (code_root / "plain").mkdir()
    data = (await http.get("/api/v1/workspaces")).json()
    names = {child["name"] for child in data["items"][0]["children"]}
    assert names == {"plain"}


async def test_create_session_with_workspace_inside_root(client, demo_repo: Path):
    http, _ = client
    resp = await http.post("/api/v1/sessions", json={"workspace": str(demo_repo)})
    assert resp.status_code == 201, resp.text
    session = resp.json()
    # ADE：绑定 git 仓库的会话自动开 worktree（分支 ade/<sid>），工作区指向 worktree
    assert session["worktree_status"] == "active"
    assert session["branch"] == f"ade/{session['id']}"
    assert session["workspace"] == str(demo_repo / ".ade" / "worktrees" / session["id"])
    assert Path(session["workspace"]).is_dir()
    assert session["repo"] == str(demo_repo)


async def test_create_session_default_workspace(client, demo_repo: Path):
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    # 普通对话：默认工作区根下按 session id 建目录，不绑定仓库
    assert session["workspace"] == str(demo_repo.parent / "sessions" / session["id"])
    assert Path(session["workspace"]).is_dir()
    assert session["repo"] is None
    assert session["project_id"] is None


async def test_create_session_workspace_outside_root_rejected(client, tmp_path: Path):
    http, _ = client
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    resp = await http.post("/api/v1/sessions", json={"workspace": str(outside)})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_request"


async def test_create_session_workspace_missing_dir_rejected(client, code_root: Path):
    http, _ = client
    resp = await http.post("/api/v1/sessions", json={"workspace": str(code_root / "nope")})
    assert resp.status_code == 400


async def test_create_session_repo_must_be_git(client, code_root: Path):
    http, _ = client
    plain = code_root / "plain"
    plain.mkdir()
    resp = await http.post("/api/v1/sessions", json={"workspace": str(plain), "repo": str(plain)})
    assert resp.status_code == 400


async def test_create_session_repo_outside_root_rejected(client, tmp_path: Path):
    http, _ = client
    resp = await http.post("/api/v1/sessions", json={"repo": str(tmp_path / "elsewhere")})
    assert resp.status_code == 400


async def test_plain_workspace_keeps_repo_none(client, code_root: Path):
    http, _ = client
    plain = code_root / "docs"
    plain.mkdir()
    session = (await http.post("/api/v1/sessions", json={"workspace": str(plain)})).json()
    assert session["workspace"] == str(plain)
    assert session["repo"] is None


async def test_session_detail_roundtrips_workspace(client, demo_repo: Path):
    http, _ = client
    created = (
        await http.post("/api/v1/sessions", json={"workspace": str(demo_repo), "base_ref": "main"})
    ).json()
    detail = (await http.get(f"/api/v1/sessions/{created['id']}")).json()
    assert detail["worktree_status"] == "active"
    assert detail["workspace"] == str(demo_repo / ".ade" / "worktrees" / created["id"])
    assert detail["base_ref"] == "main"
    assert detail["branch"] == f"ade/{created['id']}"
    listing = (await http.get("/api/v1/sessions")).json()
    assert listing["items"][0]["workspace"] == detail["workspace"]


async def test_create_project_clones_repo_and_lists(client, code_root: Path, demo_repo: Path):
    http, _ = client
    workspace = code_root / "proj1"
    resp = await http.post(
        "/api/v1/projects",
        json={"name": "Demo 项目", "workspace": str(workspace), "repo_url": str(demo_repo)},
    )
    assert resp.status_code == 201, resp.text
    project = resp.json()
    assert project["workspace"] == str(workspace)
    assert project["repo_url"] == str(demo_repo)
    assert (workspace / ".git").exists()

    listed = (await http.get("/api/v1/projects")).json()
    assert [item["id"] for item in listed["items"]] == [project["id"]]


async def test_project_session_opens_worktree(client, code_root: Path, demo_repo: Path):
    http, _ = client
    workspace = code_root / "proj2"
    project = (
        await http.post(
            "/api/v1/projects",
            json={"workspace": str(workspace), "repo_url": str(demo_repo)},
        )
    ).json()
    resp = await http.post("/api/v1/sessions", json={"project_id": project["id"]})
    assert resp.status_code == 201, resp.text
    session = resp.json()
    assert session["project_id"] == project["id"]
    assert session["repo"] == str(workspace)
    assert session["worktree_status"] == "active"
    assert session["workspace"] == str(workspace / ".ade" / "worktrees" / session["id"])


async def test_project_rejects_nonempty_non_repo_workspace(client, code_root: Path, demo_repo: Path):
    http, _ = client
    workspace = code_root / "busy"
    workspace.mkdir()
    (workspace / "x.txt").write_text("x")
    resp = await http.post(
        "/api/v1/projects",
        json={"workspace": str(workspace), "repo_url": str(demo_repo)},
    )
    assert resp.status_code == 400
    assert "不是 git 仓库" in resp.json()["error"]["message"]


async def test_github_https_url_conversion(client):
    api = sys.modules["portico_api_v1"]
    assert api._github_https_url("git@github.com:owner/repo.git") == "https://github.com/owner/repo.git"
    assert api._github_https_url("ssh://git@github.com/owner/repo.git") == "https://github.com/owner/repo.git"
    assert api._github_https_url("https://github.com/owner/repo.git") is None


async def test_github_https_repo_and_mirror_args(client):
    """镜像只改写 github.com 的地址；其余（gitee/本地路径）原样直连。"""
    api = sys.modules["portico_api_v1"]
    assert api._github_https_repo("git@github.com:owner/repo.git") == "https://github.com/owner/repo.git"
    assert api._github_https_repo("https://github.com/owner/repo") == "https://github.com/owner/repo.git"
    assert api._github_https_repo("https://github.com/owner/repo.git/") == "https://github.com/owner/repo.git"
    assert api._github_https_repo("https://gitee.com/owner/repo.git") is None
    assert api._github_https_repo("https://github.com/owner/repo/tree/main") is None

    assert api._mirror_git_args("") == []
    assert api._mirror_git_args("   ") == []
    args = api._mirror_git_args("https://gh-proxy.com/")
    target = "url.https://gh-proxy.com/https://github.com/"
    assert f"{target}.insteadOf=https://github.com/" in args
    assert f"{target}.insteadOf=git@github.com:" in args
    assert f"{target}.insteadOf=ssh://git@github.com/" in args


def test_partial_clone_residue_is_cleared(tmp_path: Path):
    """克隆被 kill 后残留的 .git 要清掉，否则重试会误走 fetch 分支再超时一次。"""
    api = sys.modules["portico_api_v1"]
    workspace = tmp_path / "ws"
    pack = workspace / ".git" / "objects" / "pack"
    pack.mkdir(parents=True)
    (pack / "tmp_pack_abc").write_bytes(b"x" * 16)
    api._discard_partial_clone(workspace)
    assert workspace.is_dir()
    assert list(workspace.iterdir()) == []


async def test_project_creates_nested_workspace_parents(client, code_root: Path, demo_repo: Path):
    http, _ = client
    workspace = code_root / "nested" / "deep" / "proj"
    resp = await http.post(
        "/api/v1/projects",
        json={"workspace": str(workspace), "repo_url": str(demo_repo)},
    )
    assert resp.status_code == 201, resp.text
    assert (workspace / ".git").exists()


async def test_sync_project_fetches_new_commits(client, code_root: Path, demo_repo: Path):
    """项目同步由服务端 fetch/pull；新会话会拿到新 HEAD。"""
    http, _ = client
    workspace = code_root / "proj-sync"
    project = (
        await http.post(
            "/api/v1/projects",
            json={"name": "Sync 项目", "workspace": str(workspace), "repo_url": str(demo_repo)},
        )
    ).json()
    (demo_repo / "new.txt").write_text("new\n")
    subprocess.run(["git", "-C", str(demo_repo), "add", "new.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(demo_repo),
            "-c",
            "user.email=t@example.com",
            "-c",
            "user.name=t",
            "commit",
            "-qm",
            "new",
        ],
        check=True,
    )
    new_head = subprocess.run(
        ["git", "-C", str(demo_repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    resp = await http.post(f"/api/v1/projects/{project['id']}/sync")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["head"] == new_head
    assert body["project"]["updated_at"] >= project["updated_at"]
    assert (workspace / "new.txt").exists()


def _commit(repo: Path, name: str) -> str:
    """在仓库里加一个文件并提交，返回新 HEAD。"""
    (repo / name).write_text(name + "\n")
    subprocess.run(["git", "-C", str(repo), "add", name], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.email=t@example.com",
            "-c",
            "user.name=t",
            "commit",
            "-qm",
            name,
        ],
        check=True,
    )
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _origin(workspace: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(workspace), "remote", "get-url", "origin"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def github_mirror(tmp_path: Path, demo_repo: Path) -> tuple[str, Path]:
    """把 demo_repo 摆成「镜像上的 GitHub 仓库」，返回 (file:// 前缀, 裸仓库路径)。

    目录布局必须和 `_mirror_git_args` 拼出来的地址一致：
    `<前缀>/https://github.com/owner/repo.git`。
    """
    root = tmp_path / "mirror"
    bare = root / "https:" / "github.com" / "owner" / "repo.git"
    bare.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(demo_repo), str(bare)], check=True)
    return f"file://{root}", bare


@pytest.mark.parametrize(
    "repo_url",
    ["https://github.com/owner/repo.git", "git@github.com:owner/repo.git"],
    ids=["https", "ssh"],
)
async def test_create_project_clones_through_mirror(
    client, code_root: Path, demo_repo: Path, github_mirror: tuple[str, Path], repo_url: str
):
    """配了 agent.git_mirror 就从镜像拉；origin 仍写回 GitHub 原始地址。"""
    http, harness = client
    prefix, _ = github_mirror
    harness.kernel.config.agent.git_mirror = prefix
    workspace = code_root / f"mirrored-{repo_url.startswith('git@')}"
    resp = await http.post(
        "/api/v1/projects",
        json={"workspace": str(workspace), "repo_url": repo_url},
    )
    assert resp.status_code == 201, resp.text
    assert (workspace / ".git").exists()
    assert _origin(workspace) == "https://github.com/owner/repo.git"
    head = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head == subprocess.run(
        ["git", "-C", str(demo_repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


async def test_sync_project_fetches_through_mirror_and_keeps_origin(
    client, code_root: Path, demo_repo: Path, github_mirror: tuple[str, Path]
):
    """同步同样走镜像：origin 不动，fetch/pull 靠 insteadOf 改写到镜像。"""
    http, harness = client
    prefix, bare = github_mirror
    harness.kernel.config.agent.git_mirror = prefix
    workspace = code_root / "mirror-sync"
    project = (
        await http.post(
            "/api/v1/projects",
            json={"workspace": str(workspace), "repo_url": "https://github.com/owner/repo.git"},
        )
    ).json()

    new_head = _commit(demo_repo, "next.txt")
    subprocess.run(["git", "-C", str(bare), "fetch", "-q", str(demo_repo), "main:main"], check=True)

    resp = await http.post(f"/api/v1/projects/{project['id']}/sync")
    assert resp.status_code == 200, resp.text
    assert resp.json()["head"] == new_head
    assert (workspace / "next.txt").exists()
    assert _origin(workspace) == "https://github.com/owner/repo.git"


async def test_create_project_falls_back_to_direct_when_mirror_fails(
    client, code_root: Path, demo_repo: Path, monkeypatch
):
    """镜像报错（非超时）时回退直连，别让镜像故障把建项目堵死。"""
    http, harness = client
    harness.kernel.config.agent.git_mirror = "https://mirror.invalid"
    api = sys.modules["portico_api_v1"]
    real = api._run_git
    attempts: list[str] = []
    github_url = "https://github.com/owner/repo.git"

    async def flaky(args, **kwargs):
        if kwargs.get("config_args"):
            attempts.append("mirror")
            raise api.InvalidRequest("镜像不可用")
        attempts.append("direct")
        # 直连那一步换成真实本地仓库，避免测试真的去访问 GitHub
        return await real([str(demo_repo) if arg == github_url else arg for arg in args], **kwargs)

    monkeypatch.setattr(api, "_run_git", flaky)
    workspace = code_root / "mirror-down"
    resp = await http.post(
        "/api/v1/projects",
        json={"workspace": str(workspace), "repo_url": github_url},
    )
    assert resp.status_code == 201, resp.text
    assert attempts == ["mirror", "direct"]
    assert (workspace / ".git").exists()


async def test_mirror_timeout_does_not_fall_back(
    client, code_root: Path, demo_repo: Path, monkeypatch
):
    """镜像超时直接返回 400：再直连一次会多等一个 300s，前端扛不住。"""
    http, harness = client
    harness.kernel.config.agent.git_mirror = "https://mirror.invalid"
    api = sys.modules["portico_api_v1"]
    attempts: list[str] = []

    async def slow(args, **kwargs):
        attempts.append("mirror" if kwargs.get("config_args") else "direct")
        raise api._GitTimeout("git 操作超时（300s）：clone --")

    monkeypatch.setattr(api, "_run_git", slow)
    resp = await http.post(
        "/api/v1/projects",
        json={
            "workspace": str(code_root / "mirror-timeout"),
            "repo_url": "https://github.com/owner/repo.git",
        },
    )
    assert resp.status_code == 400
    assert "超时" in resp.json()["error"]["message"]
    assert attempts == ["mirror"]

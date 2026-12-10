"""契约测试：api.v1 的工作区面（ADE M1-a）。

`GET /workspaces` 列出允许的工作区；`POST /sessions` 校验 workspace/repo
必须落在 `agent.allowed_roots` 内。工具与文件接口只认会话记录里的规范化路径。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"


def make_repo(path: Path) -> Path:
    """真实 git 仓库（带一次空提交），worktree 创建才不会降级。"""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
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
    assert session["workspace"] == str(demo_repo.parent)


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

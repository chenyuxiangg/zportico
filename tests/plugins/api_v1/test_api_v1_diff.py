"""契约测试：单文件 diff 接口（`GET /sessions/{id}/diff`）。

覆盖 worktree 会话的已跟踪改动、未提交改动、未跟踪新文件、路径围栏，
以及普通非 git 工作区的明确报错。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"


def git(*args: str, cwd: Path | None = None) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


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


async def _repo_session(http: httpx.AsyncClient, code_root: Path) -> dict:
    repo = code_root / "repo"
    repo.mkdir()
    git("init", "-q", "-b", "main", str(repo))
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "init", cwd=repo)
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    assert session["worktree_status"] == "active"
    return session


async def test_diff_includes_uncommitted_and_untracked_changes(client):
    http, code_root = client
    session = await _repo_session(http, code_root)
    worktree = Path(session["workspace"])

    (worktree / "README.md").write_text("# demo\n\nmore\n", encoding="utf-8")
    (worktree / "new.py").write_text("a = 1\nb = 2\n", encoding="utf-8")

    tracked = (await http.get(f"/api/v1/sessions/{session['id']}/diff?path=README.md")).json()
    assert tracked["path"] == "README.md"
    assert tracked["base"]  # 基线（会话记录里可能是解析后的 commit SHA）
    assert tracked["untracked"] is False
    assert tracked["truncated"] is False
    assert "+more" in tracked["diff"]
    assert tracked["added"] >= 1
    assert tracked["removed"] == 0

    untracked = (await http.get(f"/api/v1/sessions/{session['id']}/diff?path=new.py")).json()
    assert untracked["untracked"] is True
    assert "--- /dev/null" in untracked["diff"]
    assert "+a = 1" in untracked["diff"]
    assert "+b = 2" in untracked["diff"]
    assert untracked["added"] == 2
    assert untracked["removed"] == 0


async def test_diff_includes_committed_changes(client):
    http, code_root = client
    session = await _repo_session(http, code_root)
    worktree = Path(session["workspace"])
    (worktree / "src" / "calc.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "tweak", cwd=worktree)

    data = (await http.get(f"/api/v1/sessions/{session['id']}/diff?path=src/calc.py")).json()
    assert "+    return a + b + 0" in data["diff"]
    assert data["added"] == 1
    assert data["removed"] == 1


async def test_diff_of_unchanged_file_is_empty(client):
    http, code_root = client
    session = await _repo_session(http, code_root)
    data = (await http.get(f"/api/v1/sessions/{session['id']}/diff?path=README.md")).json()
    assert data["diff"] == ""
    assert data["added"] == 0
    assert data["removed"] == 0


async def test_diff_rejects_escape_and_sensitive_paths(client):
    http, code_root = client
    session = await _repo_session(http, code_root)
    escape = await http.get(f"/api/v1/sessions/{session['id']}/diff?path=../../etc/passwd")
    assert escape.status_code == 403
    (Path(session["workspace"]) / ".env").write_text("TOKEN=1", encoding="utf-8")
    sensitive = await http.get(f"/api/v1/sessions/{session['id']}/diff?path=.env")
    assert sensitive.status_code == 403


async def test_diff_rejects_directory(client):
    http, code_root = client
    session = await _repo_session(http, code_root)
    resp = await http.get(f"/api/v1/sessions/{session['id']}/diff?path=src")
    assert resp.status_code == 400


async def test_diff_non_git_workspace_returns_400(client):
    http, code_root = client
    workspace = code_root / "plain"
    workspace.mkdir()
    (workspace / "a.txt").write_text("a\n", encoding="utf-8")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    assert session["worktree_status"] == "none"
    resp = await http.get(f"/api/v1/sessions/{session['id']}/diff?path=a.txt")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "worktree_error"


async def test_diff_unknown_session_404(client):
    http, _ = client
    resp = await http.get("/api/v1/sessions/sess_missing/diff?path=a.txt")
    assert resp.status_code == 404

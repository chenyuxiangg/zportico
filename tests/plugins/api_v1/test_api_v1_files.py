"""契约测试：会话工作区的文件面（ADE M3-b）。

`GET /sessions/{id}/files` 列目录（跳过敏感与噪声目录）；
`GET /sessions/{id}/file` 读文本（≤1 MiB、二进制拒绝、路径围栏）。只读，免审批。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"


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


async def _session_with_workspace(http: httpx.AsyncClient, code_root: Path) -> dict:
    workspace = code_root / "plain"
    workspace.mkdir()
    (workspace / "src").mkdir()
    (workspace / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (workspace / "README.md").write_text("# demo\n", encoding="utf-8")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    assert session["worktree_status"] == "none"
    return session


async def test_list_files_returns_dirs_first(client):
    http, code_root = client
    session = await _session_with_workspace(http, code_root)
    data = (await http.get(f"/api/v1/sessions/{session['id']}/files")).json()
    types = [entry["type"] for entry in data["entries"]]
    assert types == ["dir", "file"]
    names = [entry["name"] for entry in data["entries"]]
    assert names == ["src", "README.md"]
    assert data["entries"][1]["size"] > 0


async def test_list_files_skips_sensitive_and_noise(client):
    http, code_root = client
    session = await _session_with_workspace(http, code_root)
    workspace = Path(session["workspace"])
    (workspace / "node_modules").mkdir()
    (workspace / ".git").mkdir()
    (workspace / ".env").write_text("TOKEN=1", encoding="utf-8")
    (workspace / "main.py").write_text("print(1)\n", encoding="utf-8")
    data = (await http.get(f"/api/v1/sessions/{session['id']}/files")).json()
    names = {entry["name"] for entry in data["entries"]}
    assert "main.py" in names
    assert not names & {"node_modules", ".git", ".env"}


async def test_list_files_subdir(client):
    http, code_root = client
    session = await _session_with_workspace(http, code_root)
    data = (await http.get(f"/api/v1/sessions/{session['id']}/files?path=src")).json()
    assert [entry["name"] for entry in data["entries"]] == ["calc.py"]
    assert data["entries"][0]["path"] == "src/calc.py"


async def test_read_file_content(client):
    http, code_root = client
    session = await _session_with_workspace(http, code_root)
    data = (await http.get(f"/api/v1/sessions/{session['id']}/file?path=src/calc.py")).json()
    assert "def add" in data["content"]
    assert data["path"] == "src/calc.py"
    assert data["truncated"] is False


async def test_read_file_path_escape_rejected(client, tmp_path: Path):
    http, code_root = client
    session = await _session_with_workspace(http, code_root)
    resp = await http.get(f"/api/v1/sessions/{session['id']}/file?path=../../etc/passwd")
    assert resp.status_code == 403


async def test_read_file_sensitive_rejected(client):
    http, code_root = client
    session = await _session_with_workspace(http, code_root)
    workspace = Path(session["workspace"])
    (workspace / ".env").write_text("TOKEN=1", encoding="utf-8")
    resp = await http.get(f"/api/v1/sessions/{session['id']}/file?path=.env")
    assert resp.status_code == 403


async def test_read_file_binary_rejected(client):
    http, code_root = client
    session = await _session_with_workspace(http, code_root)
    workspace = Path(session["workspace"])
    (workspace / "blob.bin").write_bytes(b"\0\1\2binary")
    resp = await http.get(f"/api/v1/sessions/{session['id']}/file?path=blob.bin")
    assert resp.status_code == 400


async def test_files_unknown_session_404(client):
    http, _ = client
    resp = await http.get("/api/v1/sessions/sess_missing/files")
    assert resp.status_code == 404


async def test_files_for_worktree_session(client):
    """绑定 git 仓库的会话：文件接口读的是 worktree 目录。"""
    http, code_root = client
    repo = code_root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "--allow-empty", "-qm", "init"],
        check=True,
    )
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "add file"],
        check=True,
    )
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    assert session["worktree_status"] == "active"
    data = (await http.get(f"/api/v1/sessions/{session['id']}/files")).json()
    names = {entry["name"] for entry in data["entries"]}
    assert "tracked.txt" in names
    assert ".ade" not in names  # worktree 目录自身不显示

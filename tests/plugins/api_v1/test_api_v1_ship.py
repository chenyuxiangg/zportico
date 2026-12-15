"""契约测试：发布闭环（ship）。

- POST /sessions/{id}/ship：--no-ff 合并 main → push origin → patch+1 tag 并推送；
- push 失败如实返回（已合并但 push_error），不回滚已完成的本地合并；
- agent 工具 ship（requires_approval）走同一条逻辑；
- 合并后的插件重载识别（affected_plugin_ids）。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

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
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as http:
            yield http, code_root, harness
    await harness.stop()


def _make_repo(root: Path, name: str) -> Path:
    repo = root / name
    repo.mkdir()
    git("init", "-q", "-b", "main", str(repo))
    (repo / "README.md").write_text("# r\n", encoding="utf-8")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "init", cwd=repo)
    return repo


async def _session_with_commit(http, root: Path, name: str) -> tuple[dict, Path, Path]:
    repo = _make_repo(root, name)
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "feature.txt").write_text("feat\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "feature", cwd=worktree)
    return session, repo, worktree


async def test_ship_merges_pushes_and_tags(client, tmp_path: Path):
    http, code_root, _ = client
    repo = _make_repo(code_root, "ship")
    origin = tmp_path / "origin.git"
    git("init", "-q", "--bare", str(origin))
    git("remote", "add", "origin", str(origin), cwd=repo)
    git("push", "-q", "origin", "main", cwd=repo)

    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "feature.txt").write_text("feat\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "feature", cwd=worktree)

    resp = await http.post(
        f"/api/v1/sessions/{session['id']}/ship", json={"push": True, "tag": True}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["pushed"] is True
    assert body["push_error"] is None
    assert body["tag"] == "v0.0.1"
    # 远端 main 收到了合并提交，tag 也推上去了
    # 显式指定 main：CI 容器里 git init --bare 的默认分支可能还是 master，
    # 裸仓库 HEAD 指向不存在的分支时 `git log` 会以 128 退出。
    assert "feature" in git("log", "--oneline", "main", cwd=origin)
    assert git("tag", "--list", cwd=origin).split() == ["v0.0.1"]
    detail = (await http.get(f"/api/v1/sessions/{session['id']}")).json()
    assert detail["worktree_status"] == "merged"


async def test_ship_push_failure_is_reported(client):
    http, code_root, _ = client
    session, repo, _ = await _session_with_commit(http, code_root, "ship-nopush")
    resp = await http.post(f"/api/v1/sessions/{session['id']}/ship", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["pushed"] is False
    assert "没有配置远端" in (body["push_error"] or "")
    assert body["tag"] is None
    # 本地合并已经完成，错误只影响推送
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "feat\n"


async def test_ship_tool_is_registered_and_requires_approval(client):
    _, _, harness = client
    providers = harness.kernel.capabilities.providers("tool_provider")
    provider = next(item.impl for item in providers if item.plugin_id == "api.v1")
    specs = {spec.name: spec for spec in provider.tools()}
    assert "ship" in specs
    assert specs["ship"].requires_approval is True


async def test_ship_tool_executes_release(client, tmp_path: Path):
    http, code_root, harness = client
    repo = _make_repo(code_root, "ship-tool")
    origin = tmp_path / "origin-tool.git"
    git("init", "-q", "--bare", str(origin))
    git("remote", "add", "origin", str(origin), cwd=repo)
    git("push", "-q", "origin", "main", cwd=repo)

    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "feature.txt").write_text("feat\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "feature", cwd=worktree)

    provider = next(
        item.impl
        for item in harness.kernel.capabilities.providers("tool_provider")
        if item.plugin_id == "api.v1"
    )
    result = await provider.execute("ship", {}, context={"session_id": session["id"]})
    assert "已推送 tag v0.0.1" in result.value
    assert git("tag", "--list", cwd=origin).split() == ["v0.0.1"]


async def test_ship_reports_plugin_reload_and_warnings(client):
    http, code_root, _ = client
    repo = _make_repo(code_root, "ship-reload")
    plugin_dir = repo / "plugins" / "fake.plugin"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "x.py").write_text("VALUE = 1\n", encoding="utf-8")
    page = repo / "web" / "src"
    page.mkdir(parents=True)
    (page / "App.tsx").write_text("export default 1\n", encoding="utf-8")
    kernel = repo / "src" / "portico" / "kernel"
    kernel.mkdir(parents=True)
    (kernel / "x.py").write_text("X = 1\n", encoding="utf-8")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "add dirs", cwd=repo)

    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "plugins" / "fake.plugin" / "x.py").write_text("VALUE = 2\n", encoding="utf-8")
    (worktree / "web" / "src" / "App.tsx").write_text("export default 2\n", encoding="utf-8")
    (worktree / "src" / "portico" / "kernel" / "x.py").write_text("X = 2\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "changes", cwd=worktree)

    resp = await http.post(
        f"/api/v1/sessions/{session['id']}/ship", json={"push": False, "tag": False}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert any("npm run build" in warning for warning in body["merge"]["warnings"])
    assert any("重启网关" in warning for warning in body["merge"]["warnings"])


async def test_ship_twice_in_same_session(client, tmp_path: Path):
    """同一会话发布过一次后，继续开发再 ship 必须仍然可用。

    回归点：ship 会把会话的 `worktree_status` 置成 `merged`，而 `_require_worktree_session`
    原先只认 `active`，于是第二轮开发的提交再也发不出去（409 会话没有活跃的 worktree）。
    """
    http, code_root, _ = client
    repo = _make_repo(code_root, "ship-twice")
    origin = tmp_path / "origin-twice.git"
    git("init", "-q", "--bare", str(origin))
    git("remote", "add", "origin", str(origin), cwd=repo)
    git("push", "-q", "origin", "main", cwd=repo)

    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])

    (worktree / "first.txt").write_text("one\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "first", cwd=worktree)
    first = await http.post(
        f"/api/v1/sessions/{session['id']}/ship", json={"push": True, "tag": True}
    )
    assert first.status_code == 200, first.text
    assert first.json()["tag"] == "v0.0.1"
    assert (await http.get(f"/api/v1/sessions/{session['id']}")).json()[
        "worktree_status"
    ] == "merged"

    # 同一会话接着开发第二轮：提交新改动
    (worktree / "second.txt").write_text("two\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "second", cwd=worktree)

    detail = (await http.get(f"/api/v1/sessions/{session['id']}")).json()
    assert detail["worktree_status"] == "active"
    status = (await http.get(f"/api/v1/sessions/{session['id']}/worktree")).json()
    assert status["status"] == "active"
    # 只有第二轮的提交算「待合并」，第一轮已发布的改动不再重复计入
    assert status["commits_ahead"] == 1
    assert [f["path"] for f in status["files"]] == ["second.txt"]

    second = await http.post(
        f"/api/v1/sessions/{session['id']}/ship", json={"push": True, "tag": True}
    )
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["pushed"] is True
    assert body["push_error"] is None
    assert body["tag"] == "v0.0.2"
    assert "second" in git("log", "--oneline", "main", cwd=origin)
    assert sorted(git("tag", "--list", cwd=origin).split()) == ["v0.0.1", "v0.0.2"]


async def test_delete_after_ship_then_new_commit_requires_confirm(client, tmp_path: Path):
    """ship 过一轮后再提交，删除仍要 confirm（缓存里的 merged 不能当免死金牌）。"""
    http, code_root, _ = client
    session, repo, worktree = await _session_with_commit(http, code_root, "ship-del")
    first = await http.post(
        f"/api/v1/sessions/{session['id']}/ship", json={"push": False, "tag": False}
    )
    assert first.status_code == 200, first.text

    (worktree / "later.txt").write_text("later\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "later", cwd=worktree)

    resp = await http.delete(f"/api/v1/sessions/{session['id']}")
    assert resp.status_code == 409, resp.text
    assert resp.json()["error"]["code"] == "conflict"


async def test_ship_without_new_commits_says_nothing_to_release(client, tmp_path: Path):
    """已经合并、之后没有新提交时 ship：409 且提示「没有新的提交」，不是状态坏了。"""
    http, code_root, _ = client
    session, repo, _ = await _session_with_commit(http, code_root, "ship-idle")
    first = await http.post(
        f"/api/v1/sessions/{session['id']}/ship", json={"push": False, "tag": False}
    )
    assert first.status_code == 200, first.text

    resp = await http.post(
        f"/api/v1/sessions/{session['id']}/ship", json={"push": False, "tag": False}
    )
    assert resp.status_code == 409, resp.text
    assert "没有新的提交" in resp.json()["error"]["message"]


def test_affected_plugin_ids(tmp_path: Path):
    from portico.kernel.plugins import affected_plugin_ids

    repo = tmp_path / "repo"
    plugin = repo / "plugins" / "demo.plugin"
    plugin.mkdir(parents=True)
    infos = [
        {"id": "demo.plugin", "state": "active", "source": str(plugin)},
        {"id": "other.plugin", "state": "active", "source": str(repo / "plugins" / "other")},
        {"id": "disabled.plugin", "state": "failed", "source": str(repo / "plugins" / "disabled")},
    ]
    changed = ["plugins/demo.plugin/x.py", "README.md", "plugins/disabled/x.py"]
    assert affected_plugin_ids(changed, infos, repo) == ["demo.plugin"]
    assert affected_plugin_ids([], infos, repo) == []
    assert affected_plugin_ids(["plugins/demo.plugin/x.py"], [], repo) == []

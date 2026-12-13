"""契约测试：质量门与合并闭环（ADE M6）。

- WorktreeService.run_quality_gate：通过 / 失败 / 超时 / 空命令；
- api.v1：质量门端点按 HEAD 缓存、失败拒绝合并（409 + details.gate）、
  通过后合并并返回 gate / reloaded / warnings；
- 合并后的插件重载识别（affected_plugin_ids）。
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.worktree import WorktreeService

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


# ---------- 质量门执行器 ----------


def test_gate_passes(repo: Path, tmp_path: Path):
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_gate")
    result = svc.run_quality_gate(
        worktree=Path(info.worktree),
        commands=[
            {"name": "echo", "command": "echo ok"},
            {"name": "true", "command": "true"},
        ],
    )
    assert result["passed"] is True
    assert [item["name"] for item in result["results"]] == ["echo", "true"]
    assert all(item["exit_code"] == 0 for item in result["results"])


def test_gate_fails_and_keeps_output(repo: Path):
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_fail")
    result = svc.run_quality_gate(
        worktree=Path(info.worktree),
        commands=[{"name": "fail", "command": "echo boom >&2; exit 2"}],
    )
    assert result["passed"] is False
    check = result["results"][0]
    assert check["exit_code"] == 2
    assert "boom" in check["output"]


def test_gate_timeout(repo: Path):
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_timeout")
    started = time.monotonic()
    result = svc.run_quality_gate(
        worktree=Path(info.worktree),
        commands=[{"name": "slow", "command": "sleep 5", "timeout_s": 0.3}],
    )
    assert result["passed"] is False
    check = result["results"][0]
    assert check["timed_out"] is True
    assert time.monotonic() - started < 3


def test_gate_empty_commands(repo: Path):
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_empty")
    result = svc.run_quality_gate(worktree=Path(info.worktree), commands=[])
    assert result == {"passed": True, "results": []}


# ---------- api.v1 ----------


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    harness.register_fakes()
    code_root = tmp_path / "code"
    code_root.mkdir()
    harness.kernel.config.agent.allowed_roots = [str(code_root)]
    harness.kernel.config.agent.default_workspace = str(code_root)
    harness.kernel.config.agent.quality_gate_commands = [
        {"name": "ready", "command": "test -f READY"}
    ]
    harness.kernel.config.agent.quality_gate_timeout_s = 30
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


async def test_gate_endpoint_caches_by_head(client):
    http, code_root, _ = client
    repo = _make_repo(code_root, "gate")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "READY").write_text("ok\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "ready", cwd=worktree)

    first = (await http.post(f"/api/v1/sessions/{session['id']}/quality-gate")).json()
    assert first["passed"] is True
    assert first["cached"] is False
    assert [check["name"] for check in first["checks"]] == ["ready"]

    second = (await http.post(f"/api/v1/sessions/{session['id']}/quality-gate")).json()
    assert second["passed"] is True
    assert second["cached"] is True


async def test_gate_failure_blocks_merge(client):
    http, code_root, _ = client
    repo = _make_repo(code_root, "blocked")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "feature.txt").write_text("feat\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "feature", cwd=worktree)

    resp = await http.post(f"/api/v1/sessions/{session['id']}/merge")
    assert resp.status_code == 409
    body = resp.json()
    assert body["error"]["code"] == "conflict"
    assert body["error"]["details"]["gate"]["passed"] is False
    assert "质量门" in body["error"]["message"]
    # 主分支没有被改动
    assert not (repo / "feature.txt").exists()
    assert "feature" not in git("log", "--oneline", cwd=repo)


async def test_merge_after_gate_passes(client):
    http, code_root, _ = client
    repo = _make_repo(code_root, "merged")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "READY").write_text("ok\n", encoding="utf-8")
    (worktree / "feature.txt").write_text("feat\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "feature", cwd=worktree)

    resp = await http.post(f"/api/v1/sessions/{session['id']}/merge")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["gate"]["passed"] is True
    assert body["gate"]["cached"] is False
    assert body["reloaded"] == []
    assert body["warnings"] == []
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "feat\n"
    detail = (await http.get(f"/api/v1/sessions/{session['id']}")).json()
    assert detail["worktree_status"] == "merged"


async def test_merge_reports_plugin_reload_and_warnings(client):
    http, code_root, _ = client
    repo = _make_repo(code_root, "reload")
    # 造一个「插件目录」与前端/内核改动，验证重载与提示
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
    (worktree / "READY").write_text("ok\n", encoding="utf-8")
    (worktree / "plugins" / "fake.plugin" / "x.py").write_text("VALUE = 2\n", encoding="utf-8")
    (worktree / "web" / "src" / "App.tsx").write_text("export default 2\n", encoding="utf-8")
    (worktree / "src" / "portico" / "kernel" / "x.py").write_text("X = 2\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "changes", cwd=worktree)

    resp = await http.post(f"/api/v1/sessions/{session['id']}/merge")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert any("npm run build" in warning for warning in body["warnings"])
    assert any("重启网关" in warning for warning in body["warnings"])


async def test_merge_without_gate_commands_passes(client):
    http, code_root, harness = client
    harness.kernel.config.agent.quality_gate_commands = []
    repo = _make_repo(code_root, "nogate")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "feature.txt").write_text("x\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "f", cwd=worktree)
    resp = await http.post(f"/api/v1/sessions/{session['id']}/merge")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["gate"]["passed"] is True
    assert body["gate"]["checks"] == []


# ---------- 受影响的插件识别 ----------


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


async def test_gate_force_bypasses_cache(client):
    http, code_root, _ = client
    repo = _make_repo(code_root, "force")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "READY").write_text("ok\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "ready", cwd=worktree)

    first = (await http.post(f"/api/v1/sessions/{session['id']}/quality-gate")).json()
    assert first["cached"] is False
    cached = (await http.post(f"/api/v1/sessions/{session['id']}/quality-gate")).json()
    assert cached["cached"] is True
    # 手动「运行质量门」= force，必须真的重跑，而不是把缓存再吐一遍
    forced = (
        await http.post(f"/api/v1/sessions/{session['id']}/quality-gate?force=true")
    ).json()
    assert forced["cached"] is False
    assert forced["passed"] is True


async def test_dirty_worktree_invalidates_gate_cache(client):
    http, code_root, _ = client
    repo = _make_repo(code_root, "dirty")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "READY").write_text("ok\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "ready", cwd=worktree)

    passed = (await http.post(f"/api/v1/sessions/{session['id']}/quality-gate")).json()
    assert passed["passed"] is True and passed["cached"] is False

    # 改了工作树但没提交：HEAD 没变，缓存也必须失效（测试的是当前树）
    (worktree / "READY").unlink()
    rerun = (await http.post(f"/api/v1/sessions/{session['id']}/quality-gate")).json()
    assert rerun["cached"] is False
    assert rerun["passed"] is False


def test_gate_env_does_not_inherit_auth_or_token(repo: Path, monkeypatch):
    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_env")
    monkeypatch.setenv("PORTICO_AUTH_PASSWORD", "should-not-leak")
    monkeypatch.setenv("PORTICO_GIT_TOKEN", "token-should-not-leak")
    result = svc.run_quality_gate(
        worktree=Path(info.worktree),
        commands=[
            {
                "name": "env",
                "command": (
                    f"{sys.executable} -c \"import os;"
                    "print(os.environ.get('PORTICO_AUTH_PASSWORD',''));"
                    "print(os.environ.get('PORTICO_GIT_TOKEN',''))\""
                ),
            }
        ],
    )
    assert result["passed"] is True
    output = result["results"][0]["output"]
    assert "should-not-leak" not in output
    assert "token-should-not-leak" not in output


async def test_ship_merges_pushes_and_tags(client, tmp_path: Path):
    http, code_root, _ = client
    repo = _make_repo(code_root, "ship")
    origin = tmp_path / "origin.git"
    git("init", "-q", "--bare", str(origin))
    git("remote", "add", "origin", str(origin), cwd=repo)
    git("push", "-q", "origin", "main", cwd=repo)

    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "READY").write_text("ok\n", encoding="utf-8")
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
    assert git("log", "--oneline", cwd=origin).strip()
    assert git("tag", "--list", cwd=origin).split() == ["v0.0.1"]
    detail = (await http.get(f"/api/v1/sessions/{session['id']}")).json()
    assert detail["worktree_status"] == "merged"


async def test_ship_gate_failure_does_not_merge(client):
    http, code_root, _ = client
    repo = _make_repo(code_root, "ship-blocked")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(repo)})).json()
    worktree = Path(session["workspace"])
    (worktree / "feature.txt").write_text("feat\n", encoding="utf-8")
    git("add", ".", cwd=worktree)
    git("commit", "-qm", "feature", cwd=worktree)
    resp = await http.post(f"/api/v1/sessions/{session['id']}/ship", json={})
    assert resp.status_code == 409
    assert not (repo / "feature.txt").exists()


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
    (worktree / "READY").write_text("ok\n", encoding="utf-8")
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

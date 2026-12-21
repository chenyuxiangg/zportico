"""契约测试：项目级沙箱权限覆盖（`GET/PUT /projects/{id}/agent`）。

四条底线：

1. 项目只能把沙箱改得比全局**更严**，放宽默认 400（要部署方开
   `agent.allow_project_relax`）；
2. 只能覆盖白名单字段，`allowed_roots` 这种部署级边界一律拒绝；
3. 写什么读什么，`{}` 等于清除覆盖、完全继承全局；
4. 没覆盖的会话拿到的生效值与加这个功能之前完全一样（全继承全局）。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"


def _make_repo(path: Path) -> Path:
    """真实 git 仓库：`POST /projects` 会 clone，空目录过不了这一关。"""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "--allow-empty", "-qm", "init"],
        check=True,
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        },
    )
    return path


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    harness.register_fakes()
    code_root = tmp_path / "code"
    code_root.mkdir()
    _make_repo(tmp_path / "src-repo")
    harness.kernel.config.agent.allowed_roots = [str(code_root)]
    harness.kernel.config.agent.default_workspace = str(code_root)
    harness.kernel.config.agent.bash_sandbox = "auto"
    harness.kernel.config.agent.approval_mode = "manual"
    harness.kernel.config.agent.auto_approve = ["read", "glob"]
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as http:
            yield http, harness, code_root, tmp_path / "src-repo"
    await harness.stop()


async def _make_project(
    http: httpx.AsyncClient, code_root: Path, repo: Path, name: str = "proj"
) -> dict:
    """建一个真实项目：workspace 落在 allowed_roots 内，repo_url 指向本地仓库。"""
    resp = await http.post(
        "/api/v1/projects",
        json={"name": name, "workspace": str(code_root / name), "repo_url": str(repo)},
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


# ---------- 读取默认值 ----------


async def test_get_reports_inherited_and_effective(client):
    http, _, code_root, repo = client
    project = await _make_project(http, code_root, repo)
    resp = await http.get(f"/api/v1/projects/{project['id']}/agent")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["project_id"] == project["id"]
    assert body["overrides"] == {}
    # 没覆盖时最终生效值就是全局值。
    assert body["effective"]["bash_sandbox"] == "auto"
    assert body["effective"]["approval_mode"] == "manual"
    assert body["inherited"] == body["effective"]
    assert body["allow_relax"] is False
    assert body["fields"] == [
        "bash_sandbox",
        "sandbox_network",
        "approval_mode",
        "auto_approve",
        "secret_masks",
        "extra_read_roots",
        "extra_write_roots",
    ]
    # 额外授权目录没有全局对应项：继承恒为空，未配置时不影响任何行为。
    assert body["inherited"]["extra_read_roots"] == []
    assert body["inherited"]["extra_write_roots"] == []
    assert body["effective"]["extra_read_roots"] == []
    assert body["effective"]["extra_write_roots"] == []


async def test_project_out_carries_overrides(client):
    http, _, code_root, repo = client
    project = await _make_project(http, code_root, repo, "with-agent")
    assert project["agent"] == {}
    await http.put(
        f"/api/v1/projects/{project['id']}/agent", json={"agent": {"bash_sandbox": "bwrap"}}
    )
    listed = (await http.get("/api/v1/projects")).json()["items"]
    from_list = next(item for item in listed if item["id"] == project["id"])
    assert from_list["agent"] == {"bash_sandbox": "bwrap"}


async def test_unknown_project_404(client):
    http, _, code_root, repo = client
    assert (await http.get("/api/v1/projects/nope/agent")).status_code == 404
    resp = await http.put("/api/v1/projects/nope/agent", json={"agent": {}})
    assert resp.status_code == 404


# ---------- 写入：只能更严 ----------


async def test_put_stricter_override_round_trips(client):
    http, _, code_root, repo = client
    project = await _make_project(http, code_root, repo, "stricter")
    resp = await http.put(
        f"/api/v1/projects/{project['id']}/agent",
        json={
            "agent": {
                "bash_sandbox": "bwrap",
                "sandbox_network": False,
                "approval_mode": "always",
                "auto_approve": ["read"],
            }
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["overrides"] == {
        "bash_sandbox": "bwrap",
        "sandbox_network": False,
        "approval_mode": "always",
        "auto_approve": ["read"],
    }
    assert body["effective"]["bash_sandbox"] == "bwrap"
    assert body["effective"]["sandbox_network"] is False
    # 全局值不变，只有这一个项目被收紧。
    assert body["inherited"]["bash_sandbox"] == "auto"
    again = (await http.get(f"/api/v1/projects/{project['id']}/agent")).json()
    assert again["overrides"] == body["overrides"]


@pytest.mark.parametrize(
    ("payload", "needle"),
    [
        ({"bash_sandbox": "none"}, "更宽松"),
        ({"approval_mode": "auto"}, "更宽松"),
        ({"auto_approve": ["read", "glob", "bash"]}, "bash"),
    ],
    ids=["sandbox", "approval", "auto-approve"],
)
async def test_put_refuses_to_relax_global_boundary(client, payload: dict, needle: str):
    http, _, code_root, repo = client
    project = await _make_project(http, code_root, repo, "relax")
    resp = await http.put(f"/api/v1/projects/{project['id']}/agent", json={"agent": payload})
    assert resp.status_code == 400, resp.text
    assert needle in resp.text
    # 拒绝就是一点都不写：覆盖仍然是空的。
    body = (await http.get(f"/api/v1/projects/{project['id']}/agent")).json()
    assert body["overrides"] == {}


async def test_put_refuses_to_reopen_network_after_global_closes_it(client):
    """全局断网时项目不能单独放开：这是最容易把部署方边界拆掉的一项。"""
    http, harness, code_root, repo = client
    harness.kernel.config.agent.sandbox_network = False
    project = await _make_project(http, code_root, repo, "net")
    resp = await http.put(
        f"/api/v1/projects/{project['id']}/agent", json={"agent": {"sandbox_network": True}}
    )
    assert resp.status_code == 400, resp.text
    assert "网络" in resp.text


async def test_put_rejects_non_whitelisted_field(client):
    http, _, code_root, repo = client
    project = await _make_project(http, code_root, repo, "roots")
    resp = await http.put(
        f"/api/v1/projects/{project['id']}/agent",
        json={"agent": {"allowed_roots": ["/"]}},
    )
    assert resp.status_code == 400, resp.text
    assert "allowed_roots" in resp.text


async def test_put_rejects_missing_mask_path(client):
    http, _, code_root, repo = client
    project = await _make_project(http, code_root, repo, "masks")
    resp = await http.put(
        f"/api/v1/projects/{project['id']}/agent",
        json={"agent": {"secret_masks": ["/definitely/not/here"]}},
    )
    assert resp.status_code == 400, resp.text
    assert "/definitely/not/here" in resp.text


async def test_empty_agent_clears_override(client):
    http, _, code_root, repo = client
    project = await _make_project(http, code_root, repo, "clear")
    url = f"/api/v1/projects/{project['id']}/agent"
    await http.put(url, json={"agent": {"bash_sandbox": "bwrap"}})
    resp = await http.put(url, json={"agent": {}})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["overrides"] == {}
    assert body["effective"] == body["inherited"]


# ---------- 放宽开关 ----------


async def test_relax_switch_allows_loosening(client):
    http, harness, code_root, repo = client
    harness.kernel.config.agent.bash_sandbox = "bwrap"
    harness.kernel.config.agent.allow_project_relax = True
    project = await _make_project(http, code_root, repo, "relaxed")
    resp = await http.put(
        f"/api/v1/projects/{project['id']}/agent", json={"agent": {"bash_sandbox": "none"}}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["allow_relax"] is True
    assert body["overrides"] == {"bash_sandbox": "none"}


# ---------- 全局事后收紧 ----------


async def test_stale_override_degrades_after_global_tightens(client):
    http, harness, code_root, repo = client
    project = await _make_project(http, code_root, repo, "stale")
    url = f"/api/v1/projects/{project['id']}/agent"
    # 全局 none 时写入 auto（更严，允许）。
    harness.kernel.config.agent.bash_sandbox = "none"
    assert (await http.put(url, json={"agent": {"bash_sandbox": "auto"}})).status_code == 200
    # 部署方之后收紧到 bwrap：项目那份 auto 就不该再生效。
    harness.kernel.config.agent.bash_sandbox = "bwrap"
    body = (await http.get(url)).json()
    assert body["overrides"] == {}
    assert body["effective"]["bash_sandbox"] == "bwrap"


# ---------- 解析服务读真库 ----------


async def test_policy_service_reads_overrides_from_database(client):
    """端到端：`PUT` 写进 `projects.agent_json`，解析服务按会话读出来。

    这是最容易断的一环——配置存进去了但执行侧读不到，界面上看不出来。
    """
    http, harness, code_root, repo = client
    project = await _make_project(http, code_root, repo, "runtime")
    session = (await http.post("/api/v1/sessions", json={"project_id": project["id"]})).json()

    service = harness.kernel.capabilities.require("project_policy")
    # 还没配覆盖：全继承全局。
    assert service.session_executor_policy(session["id"]) == {}

    await http.put(
        f"/api/v1/projects/{project['id']}/agent",
        json={
            "agent": {
                "bash_sandbox": "bwrap",
                "sandbox_network": False,
                "approval_mode": "always",
            }
        },
    )
    # 已存在的会话立刻拿到新边界，不需要重建会话。
    assert service.session_executor_policy(session["id"]) == {
        "bash_sandbox": "bwrap",
        "sandbox_network": False,
    }
    assert service.session_approval_policy(session["id"]) == {"approval_mode": "always"}

    # 清空覆盖 → 回到继承。
    await http.put(f"/api/v1/projects/{project['id']}/agent", json={"agent": {}})
    assert service.session_executor_policy(session["id"]) == {}


# ---------- 派生会话不能借道绕开项目边界 ----------


async def test_derived_sessions_inherit_parent_project_policy(client):
    """子 Agent / workflow 的派生会话沿用父会话的项目边界。

    `tools_subagent` 与 `tools_workflow` 用 `sess_x/subagent/<id>`、
    `sess_x/workflow/<id>` 这种派生 id 发起模型调用，它们在 `sessions` 表里
    没有行。如果解析只看原样的 id，派生上下文就会拿到空覆盖 = 全继承全局，
    于是在「离线 + 强沙箱」的项目里派个子 Agent 反而能联网、能不上沙箱——
    这正是项目级边界要防的事。
    """
    http, harness, code_root, repo = client
    project = await _make_project(http, code_root, repo, "derived")
    session = (await http.post("/api/v1/sessions", json={"project_id": project["id"]})).json()
    await http.put(
        f"/api/v1/projects/{project['id']}/agent",
        json={"agent": {"bash_sandbox": "bwrap", "sandbox_network": False}},
    )

    service = harness.kernel.capabilities.require("project_policy")
    expected = {"bash_sandbox": "bwrap", "sandbox_network": False}
    for derived in (
        f"{session['id']}/subagent/child_1",
        f"{session['id']}/workflow/node_1",
        # 子 Agent 里再派生子 Agent：要能一路回溯下去。
        f"{session['id']}/subagent/child_1/subagent/child_2",
    ):
        assert service.session_executor_policy(derived) == expected, derived


async def test_derived_session_of_unknown_root_gets_no_override(client):
    """回溯到不存在就停：不能凭空给一个陌生 id 套上别人的边界。"""
    _, harness, _, _ = client
    service = harness.kernel.capabilities.require("project_policy")
    assert service.session_executor_policy("sess_missing/subagent/x") == {}
    assert service.session_executor_policy("") == {}


# ---------- 项目级「可访问目录 / 文件」 ----------


def _shared_dirs(code_root: Path) -> tuple[Path, Path]:
    """在 allowed_roots（code_root）内造两个可授权的目录。"""
    reads = code_root / "shared-docs"
    reads.mkdir(parents=True, exist_ok=True)
    (reads / "spec.md").write_text("# 共享规范\n", encoding="utf-8")
    writes = code_root / "scratch"
    writes.mkdir(parents=True, exist_ok=True)
    return reads, writes


async def test_extra_roots_require_relax_switch(client):
    """授权额外目录 = 碰工作区之外 = 放宽：开关没开就 400，并点名提示。"""
    http, _, code_root, repo = client
    reads, _ = _shared_dirs(code_root)
    project = await _make_project(http, code_root, repo, "roots-off")
    resp = await http.put(
        f"/api/v1/projects/{project['id']}/agent",
        json={"agent": {"extra_read_roots": [str(reads)]}},
    )
    assert resp.status_code == 400, resp.text
    assert "allow_project_relax" in resp.text


async def test_extra_roots_outside_allowed_roots_rejected_even_with_relax(client, tmp_path):
    """硬上限：即使开了放宽开关，也不能越出部署方的 allowed_roots。"""
    http, harness, code_root, repo = client
    harness.kernel.config.agent.allow_project_relax = True
    outside = tmp_path / "outside-root"
    outside.mkdir()
    project = await _make_project(http, code_root, repo, "roots-escape")
    resp = await http.put(
        f"/api/v1/projects/{project['id']}/agent",
        json={"agent": {"extra_read_roots": [str(outside)]}},
    )
    assert resp.status_code == 400, resp.text
    assert "allowed_roots 是硬上限" in resp.text


async def test_extra_roots_missing_path_rejected(client):
    """写错路径要当场 400：否则工具侧静默退回「只有工作区」，界面上看不出来。"""
    http, harness, code_root, repo = client
    harness.kernel.config.agent.allow_project_relax = True
    project = await _make_project(http, code_root, repo, "roots-typo")
    resp = await http.put(
        f"/api/v1/projects/{project['id']}/agent",
        json={"agent": {"extra_read_roots": [str(code_root / "no-such-dir")]}},
    )
    assert resp.status_code == 400, resp.text
    assert "不存在" in resp.text


async def test_extra_roots_reject_plain_file(client):
    """要的是目录：给一个文件应当被拒（围栏按目录前缀判定）。"""
    http, harness, code_root, repo = client
    harness.kernel.config.agent.allow_project_relax = True
    a_file = code_root / "afile.txt"
    a_file.write_text("x\n", encoding="utf-8")
    project = await _make_project(http, code_root, repo, "roots-file")
    resp = await http.put(
        f"/api/v1/projects/{project['id']}/agent",
        json={"agent": {"extra_read_roots": [str(a_file)]}},
    )
    assert resp.status_code == 400, resp.text
    assert "不是目录" in resp.text


async def test_extra_roots_persist_and_reach_the_fence(client):
    """端到端：存进去的额外目录要能被执行侧读到，并且真的放开/收紧对了。"""
    http, harness, code_root, repo = client
    harness.kernel.config.agent.allow_project_relax = True
    reads, writes = _shared_dirs(code_root)
    project = await _make_project(http, code_root, repo, "roots-ok")
    resp = await http.put(
        f"/api/v1/projects/{project['id']}/agent",
        json={
            "agent": {
                "extra_read_roots": [str(reads)],
                "extra_write_roots": [str(writes)],
            }
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["overrides"] == {
        "extra_read_roots": [str(reads)],
        "extra_write_roots": [str(writes)],
    }

    session = (await http.post("/api/v1/sessions", json={"project_id": project["id"]})).json()
    service = harness.kernel.capabilities.require("project_policy")
    policy = service.session_policy(session["id"])
    assert policy["extra_read_roots"] == [str(reads)]
    assert policy["extra_write_roots"] == [str(writes)]

    # 围栏按这份授权算出「工作区 + 两个额外根」。
    from portico.kernel.fs import WorkspaceFS

    fs = WorkspaceFS(
        session["workspace"],
        extra_read=policy.get("extra_read_roots"),
        extra_write=policy.get("extra_write_roots"),
    )
    assert fs.read_text(reads / "spec.md") == "# 共享规范\n"
    fs.write_text(writes / "note.txt", "new\n")
    assert (writes / "note.txt").read_text() == "new\n"
    # 只读根不许写。
    import pytest as _pytest

    from portico.kernel.errors import PermissionDenied

    with _pytest.raises(PermissionDenied):
        fs.write_text(reads / "x.txt", "x")


async def test_clearing_extra_roots_restores_fence(client):
    """清空覆盖 = 回到「只碰工作区」。"""
    http, harness, code_root, repo = client
    harness.kernel.config.agent.allow_project_relax = True
    reads, _ = _shared_dirs(code_root)
    project = await _make_project(http, code_root, repo, "roots-clear")
    await http.put(
        f"/api/v1/projects/{project['id']}/agent",
        json={"agent": {"extra_read_roots": [str(reads)]}},
    )
    session = (await http.post("/api/v1/sessions", json={"project_id": project["id"]})).json()
    service = harness.kernel.capabilities.require("project_policy")
    assert service.session_policy(session["id"]).get("extra_read_roots") == [str(reads)]

    await http.put(f"/api/v1/projects/{project['id']}/agent", json={"agent": {}})
    assert service.session_policy(session["id"]) == {}


async def test_extra_roots_degrade_when_allowed_roots_tighten(client, tmp_path):
    """部署方事后收紧 allowed_roots：库里指向旧范围的额外根自动失效（不放宽）。"""
    http, harness, code_root, repo = client
    harness.kernel.config.agent.allow_project_relax = True
    reads, _ = _shared_dirs(code_root)
    project = await _make_project(http, code_root, repo, "roots-degrade")
    await http.put(
        f"/api/v1/projects/{project['id']}/agent",
        json={"agent": {"extra_read_roots": [str(reads)]}},
    )
    session = (await http.post("/api/v1/sessions", json={"project_id": project["id"]})).json()
    service = harness.kernel.capabilities.require("project_policy")
    assert service.session_policy(session["id"]).get("extra_read_roots") == [str(reads)]

    # 全局收紧到一个不包含 reads 的地方。
    narrow = tmp_path / "narrow"
    narrow.mkdir()
    harness.kernel.config.agent.allowed_roots = [str(narrow)]
    assert service.session_policy(session["id"]) == {}

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
import pytest
from helpers import MODELS_YAML

from portico.kernel.app import create_app
from portico.kernel.errors import PermissionDenied
from portico.kernel.fs import WorkspaceFS
from portico.kernel.harness import PluginHarness
from portico.kernel.tooling import ToolCall, ToolSpec


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness: PluginHarness = make_harness(
        config_overrides={
            "agent": {
                "allowed_roots": [str(tmp_path)],
                "default_workspace": str(tmp_path),
                "approval_mode": "auto",
            }
        },
        plugins={
            "auth.worktoken": {
                "config": {
                    "mode": "bound",
                    "grantable_secrets": ["github_pat_acme", "tavily_api_key"],
                    "allowed_repo_hosts": ["github.com"],
                }
            }
        },
    )
    harness.kernel.config.models_file = tmp_path / "models.yaml"
    (tmp_path / "models.yaml").write_text(MODELS_YAML, encoding="utf-8")
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load("plugins/api_v1")
        await harness.load("plugins/tool_runtime")
        await harness.load("plugins/auth_worktoken")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
            yield http, harness
    await harness.stop()


async def _token(http: httpx.AsyncClient, **overrides) -> dict:
    body = {
        "name": overrides.pop("name", "只读"),
        "enabled": True,
        "grants": {
            "tools": {"allow": ["now", "echo"], "deny": []},
            "fs": [{"root": "$workspace", "mode": "rw"}],
            "repos": [],
            "network": {"mode": "none"},
        },
        **overrides,
    }
    response = await http.post("/api/v1/work-tokens", json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def test_token_crud_binding_and_access(client):
    http, harness = client
    token = await _token(http)
    assert token["summary"]["tools"] == 2

    session = (await http.post("/api/v1/sessions", json={"work_token_ids": [token["id"]]})).json()
    bindings = (await http.get(f"/api/v1/sessions/{session['id']}/work-tokens")).json()
    assert [item["id"] for item in bindings["direct"]] == [token["id"]]
    assert bindings["effective"][0]["id"] == token["id"]

    access = (await http.get(f"/api/v1/sessions/{session['id']}/access")).json()
    assert access["mode"] == "bound"
    assert "now" in access["effective"]["tools"]

    check = await http.post(
        f"/api/v1/sessions/{session['id']}/access/check",
        json={"resource_type": "tool", "resource": "now"},
    )
    assert check.json()["allowed"] is True
    denied = await http.post(
        f"/api/v1/sessions/{session['id']}/access/check",
        json={"resource_type": "tool", "resource": "bash"},
    )
    assert denied.json()["allowed"] is False

    tools = (await http.get(f"/api/v1/tools?session_id={session['id']}")).json()["items"]
    assert {item["name"] for item in tools} == {"now", "echo", "ask_user"}

    updated = await http.put(
        f"/api/v1/work-tokens/{token['id']}",
        json={"description": "v2", "expected_version": token["version"]},
    )
    assert updated.status_code == 200
    assert updated.json()["version"] == token["version"] + 1
    conflict = await http.put(
        f"/api/v1/work-tokens/{token['id']}",
        json={"description": "stale", "expected_version": token["version"]},
    )
    assert conflict.status_code == 400

    disabled = await http.post(f"/api/v1/work-tokens/{token['id']}/disable")
    assert disabled.json()["enabled"] is False
    assert (await http.get(f"/api/v1/sessions/{session['id']}/access")).json()["mode"] == "legacy"

    bad_delete = await http.delete(f"/api/v1/work-tokens/{token['id']}")
    assert bad_delete.status_code == 400
    deleted = await http.delete(f"/api/v1/work-tokens/{token['id']}?confirm={token['id']}")
    assert deleted.status_code == 204


async def test_project_binding_inherited_by_session(client, tmp_path: Path):
    http, harness = client
    token = await _token(http, name="项目令牌")
    db = sqlite3.connect(harness.kernel.config.storage_dir / "api_v1.db")
    now = "2026-12-22T00:00:00+00:00"
    db.execute(
        "INSERT INTO projects (id, name, workspace, repo_url, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        ("proj_test", "p", str(tmp_path), "https://github.com/acme/demo.git", now, now),
    )
    db.execute(
        "INSERT INTO sessions (id, title, created_at, updated_at, project_id, workspace)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        ("sess_test", "", now, now, "proj_test", str(tmp_path)),
    )
    db.commit()
    db.close()

    bound = await http.put(
        "/api/v1/projects/proj_test/work-tokens", json={"token_ids": [token["id"]]}
    )
    assert bound.status_code == 200
    inherited = (await http.get("/api/v1/sessions/sess_test/work-tokens")).json()
    assert inherited["direct"] == []
    assert [item["id"] for item in inherited["inherited"]] == [token["id"]]
    assert (await http.get("/api/v1/sessions/sess_test/access")).json()["mode"] == "bound"


async def test_tool_gate_denies_and_audits(client):
    http, harness = client
    token = await _token(http, name="仅 now")
    session = (await http.post("/api/v1/sessions", json={"work_token_ids": [token["id"]]})).json()
    runtime = harness.kernel.capabilities.require("tool_runtime")

    names = [spec.name for spec in runtime.list_tools(session["id"])]
    assert {"now", "echo", "ask_user"}.issubset(set(names))
    assert "bash" not in names

    denied = await runtime.decide(
        ToolCall(call_id="c1", name="read_text_file", arguments={"path": "x"}),
        session_id=session["id"],
    )
    assert denied.action == "execute"
    outcome = await runtime.execute(
        ToolCall(call_id="c1", name="read_text_file", arguments={"path": "x"}),
        session_id=session["id"],
    )
    assert outcome.status == "denied"
    assert outcome.error is not None and outcome.error.code == "PERMISSION_DENIED"

    audit = (await http.get(f"/api/v1/authz/audit?session_id={session['id']}")).json()["items"]
    assert any(item["resource"] == "read_text_file" and item["decision"] == "deny" for item in audit)



async def test_bash_requires_approval_even_when_mode_auto(client):
    """全放行就是全放行：绑定工作令牌后 bash 也不再强制挂起。

    旧行为是「bash/job_start 即使 approval_mode=auto 也必须问」，用户报过
    「点了全放行还是弹审批」；2026-12-23 改成 —— auto/never 直接放行，
    `high_risk_tools` 只在 manual / always 下加摩擦。
    授权本身不受影响：没授权时 `check_tool` 仍然 PERMISSION_DENIED。
    """
    http, harness = client
    token = await _token(
        http,
        name="允许 bash",
        grants={
            "tools": {"allow": ["bash"], "deny": []},
            "fs": [{"root": "$workspace", "mode": "rw"}],
            "repos": [],
            "network": {"mode": "none"},
        },
    )
    session = (await http.post("/api/v1/sessions", json={"work_token_ids": [token["id"]]})).json()
    runtime = harness.kernel.capabilities.require("tool_runtime")
    spec = ToolSpec(name="bash", requires_approval=False)

    # agent 段是 auto：bash 也直接执行，不再挂起。
    assert runtime._needs_approval(spec, session["id"], False) is False  # noqa: SLF001
    # 显式授权写的 grant 依然生效（只是这里已经不需要它来跳过审批了）。
    runtime.grant(session["id"], "bash")
    assert runtime._needs_approval(spec, session["id"], False) is False  # noqa: SLF001


async def test_bash_still_asks_under_manual_with_work_token(client, monkeypatch):
    """反过来钉住另一半：manual 下绑了令牌的会话里 bash 仍然要问。

    访问控制服务只在 manual / always 下护航，别把「全放行改了」
    误读成「高风险工具从此没人管」。
    """
    http, harness = client
    token = await _token(
        http,
        name="允许 bash",
        grants={
            "tools": {"allow": ["bash"], "deny": []},
            "fs": [{"root": "$workspace", "mode": "rw"}],
            "repos": [],
            "network": {"mode": "none"},
        },
    )
    session = (await http.post("/api/v1/sessions", json={"work_token_ids": [token["id"]]})).json()
    runtime = harness.kernel.capabilities.require("tool_runtime")
    spec = ToolSpec(name="bash", requires_approval=False)

    harness.kernel.config.agent = harness.kernel.config.agent.model_copy(
        update={"approval_mode": "manual"}
    )
    assert runtime._needs_approval(spec, session["id"], False) is True  # noqa: SLF001
    # 「本会话始终允许」是唯一跳过它的方式。
    runtime.grant(session["id"], "bash")
    assert runtime._needs_approval(spec, session["id"], False) is False  # noqa: SLF001


async def test_bash_in_partition_allowlist_is_not_asked(client):
    """partition 的白名单和 auto 一样，不该被高风险标记悄悄推翻。

    用户显式把 bash 写进 `auto_approve`，就是「这些别问」；在高风险标记之后
    再强制挂起等于把用户的选择吞掉 —— 与「全放行还是会弹」是同一个 bug。
    白名单外的工具仍然要问。
    """
    http, harness = client
    token = await _token(
        http,
        name="允许 bash",
        grants={
            "tools": {"allow": ["bash"], "deny": []},
            "fs": [{"root": "$workspace", "mode": "rw"}],
            "repos": [],
            "network": {"mode": "none"},
        },
    )
    session = (await http.post("/api/v1/sessions", json={"work_token_ids": [token["id"]]})).json()
    runtime = harness.kernel.capabilities.require("tool_runtime")
    spec = ToolSpec(name="bash", requires_approval=False)
    other = ToolSpec(name="job_start", requires_approval=False)

    harness.kernel.config.agent = harness.kernel.config.agent.model_copy(
        update={"approval_mode": "partition", "auto_approve": ["bash"]}
    )
    assert runtime._needs_approval(spec, session["id"], False) is False  # noqa: SLF001
    # 没进白名单的高风险工具照样问。
    assert runtime._needs_approval(other, session["id"], False) is True  # noqa: SLF001


async def test_path_guard_and_repo_credential(client):
    http, harness = client
    token = await _token(
        http,
        name="只读 + 推送",
        grants={
            "tools": {"allow": ["read", "git_push"], "deny": []},
            "fs": [{"root": "$workspace", "mode": "ro"}],
            "repos": [
                {
                    "remote": "github.com/acme/demo",
                    "actions": ["read", "push"],
                    "branches": ["feat/*"],
                    "credential_secret": "github_pat_acme",
                }
            ],
            "network": {"mode": "none"},
        },
    )
    session = (await http.post("/api/v1/sessions", json={"work_token_ids": [token["id"]]})).json()
    service = harness.kernel.capabilities.require("access_control")

    read = service.check_path(session["id"], session["workspace"], "read", workspace=session["workspace"])
    write = service.check_path(session["id"], session["workspace"], "write", workspace=session["workspace"])
    assert read.allowed is True
    assert write.allowed is False

    guard = service.path_guard(session["id"], workspace=session["workspace"])
    WorkspaceFS(session["workspace"], guard=guard).resolve("note.txt")
    try:
        WorkspaceFS(session["workspace"], guard=guard).resolve("note.txt", write=True)
    except PermissionDenied:
        pass
    else:
        raise AssertionError("只读令牌的写操作必须被 guard 拒绝")

    assert service.check_repo(session["id"], "git@github.com:acme/demo.git", "push", "feat/x").allowed
    assert not service.check_repo(session["id"], "git@github.com:acme/demo.git", "push", "main").allowed

    # 凭证值来自部署 secrets.yaml，插件只按令牌规则解析。
    (harness.kernel.config.base_dir / "secrets.yaml").write_text(
        "github_pat_acme: secret-value\n", encoding="utf-8"
    )
    credential = service.repo_credential(
        session["id"], "https://github.com/acme/demo.git", "push", "feat/x"
    )
    assert credential is not None
    assert credential.name == "github_pat_acme"
    assert credential.value == "secret-value"


async def test_multiple_tokens_are_union(client):
    http, _harness = client
    read = await _token(http, name="读")
    push = await _token(
        http,
        name="推",
        grants={
            "tools": {"allow": ["git_push"], "deny": []},
            "fs": [],
            "repos": [{"remote": "github.com/acme/demo", "actions": ["push"], "branches": ["*"]}],
            "network": {"mode": "none"},
        },
    )
    session = (await http.post("/api/v1/sessions", json={"work_token_ids": [read["id"], push["id"]]})).json()
    service = _harness.kernel.capabilities.require("access_control")
    assert service.check_tool(session["id"], "now").allowed
    assert service.check_tool(session["id"], "git_push").allowed
    assert service.check_repo(session["id"], "github.com/acme/demo", "push", "feature/x").allowed


async def test_generic_secret_is_limited_by_token_and_whitelist(client):
    http, harness = client
    token = await _token(
        http,
        name="搜索凭证",
        grants={
            "tools": {"allow": ["web_search"], "deny": []},
            "fs": [],
            "repos": [],
            "network": {"mode": "allowlist", "hosts": ["api.tavily.com"]},
            "secrets": ["tavily_api_key"],
        },
    )
    session = (await http.post("/api/v1/sessions", json={"work_token_ids": [token["id"]]})).json()
    service = harness.kernel.capabilities.require("access_control")
    (harness.kernel.config.base_dir / "secrets.yaml").write_text(
        "tavily_api_key: tvly-test\n", encoding="utf-8"
    )
    assert service.check_secret(session["id"], "tavily_api_key").allowed
    assert not service.check_secret(session["id"], "github_pat_acme").allowed
    assert service.resolve_secret(session["id"], "tavily_api_key") == "tvly-test"

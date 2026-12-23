"""凭证登记、只读探测与目录只读声明（工作令牌 v3 的「彻底版」行为）。"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest
from helpers import MODELS_YAML

from portico.kernel.app import create_app
from portico.kernel.harness import PluginHarness


def _token_body(credential: str | None = None, *, fs_root: str = "$workspace", mode: str = "ro") -> dict:
    repo = {
        "remote": "github.com/acme/widgets",
        "actions": ["read"],
        "branches": ["*"],
    }
    if credential:
        repo["credential_secret"] = credential
    return {
        "name": "凭证相关令牌",
        "enabled": True,
        "grants": {
            "tools": {"allow": ["read"], "deny": []},
            "fs": [{"root": fs_root, "mode": mode}],
            "repos": [repo],
            "network": {"mode": "none"},
        },
    }


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    """关键前提：部署 **没有** 配置 grantable_secrets，凭证只能靠界面登记。"""
    readonly = tmp_path / "shared-readonly"
    readonly.mkdir()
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
                    "grantable_secrets": [],
                    "allowed_repo_hosts": ["github.com"],
                    "high_risk_tools": ["bash"],
                    "readonly_roots": [str(readonly)],
                    "root_labels": {str(tmp_path): "共享目录"},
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
            yield http, harness, tmp_path, readonly
    await harness.stop()


async def test_registered_credential_works_without_deployment_whitelist(client):
    http, _, _, _ = client
    written = await http.put(
        "/api/v1/settings/secrets/github_pat_ui",
        json={"value": "ghp_ui_secret_value"},
    )
    assert written.status_code == 200, written.text

    registered = await http.post(
        "/api/v1/work-credentials",
        json={"name": "github_pat_ui", "platform": "github", "kind": "pat", "label": "UI PAT"},
    )
    assert registered.status_code == 201, registered.text
    assert registered.json()["registered"] is True
    assert "ghp_ui_secret_value" not in registered.text

    options = await http.get("/api/v1/work-tokens/options")
    body = options.json()
    assert body["grantable_secrets"] == []
    entry = next(item for item in body["credentials"] if item["name"] == "github_pat_ui")
    assert entry["configured"] is True
    assert entry["platform"] == "github"
    assert entry["kind"] == "pat"
    assert entry["label"] == "UI PAT"

    created = await http.post("/api/v1/work-tokens", json=_token_body("github_pat_ui"))
    assert created.status_code == 201, created.text
    assert "ghp_ui_secret_value" not in created.text


async def test_unregistered_secret_is_still_rejected(client):
    http, _, _, _ = client
    written = await http.put(
        "/api/v1/settings/secrets/api_key_orphan",
        json={"value": "orphan-value"},
    )
    assert written.status_code == 200, written.text
    created = await http.post("/api/v1/work-tokens", json=_token_body("api_key_orphan"))
    assert created.status_code == 400, created.text
    assert "未登记" in created.text


async def test_deployment_keys_cannot_be_registered_as_token_credentials(client):
    """部署密钥（模型/搜索 key）不是用户凭证：前缀不符时登记直接拒绝。"""
    http, _, _, _ = client
    await http.put("/api/v1/settings/secrets/ZHIPUAI_API_KEY", json={"value": "deploy-key"})
    response = await http.post(
        "/api/v1/work-credentials",
        json={"name": "ZHIPUAI_API_KEY", "platform": "generic", "kind": "api_key"},
    )
    assert response.status_code == 400, response.text
    assert "前缀" in response.text
    # 也没有出现在凭证清单里（清单只合成登记表与部署白名单）。
    names = {item["name"] for item in (await http.get("/api/v1/work-credentials")).json()["items"]}
    assert "ZHIPUAI_API_KEY" not in names


async def test_verify_records_result_and_rejects_unknown(client):
    http, _, _, _ = client
    await http.put("/api/v1/settings/secrets/github_pat_probe", json={"value": "ghp_probe"})
    await http.post(
        "/api/v1/work-credentials",
        json={"name": "github_pat_probe", "platform": "github", "kind": "pat"},
    )

    module = sys.modules["portico_auth_worktoken"]

    def fake_verify(**kwargs):
        assert kwargs["platform"] == "github"
        assert kwargs["kind"] == "pat"
        assert kwargs["secret"] == "ghp_probe"
        assert kwargs["remote"] == "github.com/acme/demo"
        return {
            "ok": True,
            "code": "ok",
            "detail": "可读，不可推送",
            "user": "octocat",
            "can_read": True,
            "can_push": False,
            "remote": "github.com/acme/demo",
            "checked_at": "2026-12-23T00:00:00+00:00",
        }

    original = module.verify_credential
    module.verify_credential = fake_verify  # type: ignore[assignment]
    try:
        response = await http.post(
            "/api/v1/work-credentials/github_pat_probe/verify",
            json={"remote": "github.com/acme/demo"},
        )
    finally:
        module.verify_credential = original  # type: ignore[assignment]

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert payload["can_push"] is False
    assert "ghp_probe" not in response.text

    listing = (await http.get("/api/v1/work-credentials")).json()["items"]
    entry = next(item for item in listing if item["name"] == "github_pat_probe")
    assert entry["last_verify_ok"] is True
    assert entry["last_verified_at"]
    assert entry["last_verify_detail"] == "可读，不可推送"

    missing = await http.post("/api/v1/work-credentials/not_registered/verify", json={})
    assert missing.status_code == 404, missing.text


async def test_delete_credential_blocks_while_referenced(client):
    http, _, _, _ = client
    await http.put("/api/v1/settings/secrets/github_pat_del", json={"value": "ghp_del"})
    await http.post(
        "/api/v1/work-credentials",
        json={"name": "github_pat_del", "platform": "github", "kind": "pat"},
    )
    created = await http.post("/api/v1/work-tokens", json=_token_body("github_pat_del"))
    token_id = created.json()["id"]

    blocked = await http.delete("/api/v1/work-credentials/github_pat_del")
    assert blocked.status_code == 409, blocked.text
    assert "被令牌引用" in blocked.text

    removed = await http.delete(f"/api/v1/work-tokens/{token_id}?confirm={token_id}")
    assert removed.status_code == 204, removed.text

    gone = await http.delete("/api/v1/work-credentials/github_pat_del?delete_secret=true")
    assert gone.status_code == 204, gone.text

    names = {item["name"] for item in (await http.get("/api/v1/work-credentials")).json()["items"]}
    assert "github_pat_del" not in names
    # 值也删了，重新登记会被拒（要求先写值）。
    again = await http.post(
        "/api/v1/work-credentials",
        json={"name": "github_pat_del", "platform": "github", "kind": "pat"},
    )
    assert again.status_code == 400, again.text
    assert "还没有值" in again.text


async def test_readonly_root_rejects_rw_but_allows_ro(client):
    http, _, _, readonly = client
    rejected = await http.post(
        "/api/v1/work-tokens", json=_token_body(fs_root=str(readonly), mode="rw")
    )
    assert rejected.status_code == 400, rejected.text
    assert "只读" in rejected.text

    allowed = await http.post(
        "/api/v1/work-tokens", json=_token_body(fs_root=str(readonly), mode="ro")
    )
    assert allowed.status_code == 201, allowed.text


async def test_options_expose_roots_with_writable_and_label(client):
    http, _, tmp_path, readonly = client
    body = (await http.get("/api/v1/work-tokens/options")).json()
    roots = {item["path"]: item for item in body["roots"]}
    assert str(tmp_path) in roots
    entry = roots[str(tmp_path)]
    assert entry["label"] == "共享目录"
    assert entry["writable"] is True
    assert readonly.is_dir()

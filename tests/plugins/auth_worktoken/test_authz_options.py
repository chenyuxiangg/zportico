"""工作令牌编辑器的服务端选项：工具清单、凭证清单、通配白名单。"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers import MODELS_YAML

from portico.kernel.app import create_app
from portico.kernel.harness import PluginHarness


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    """白名单里同时放精确名与通配前缀，覆盖两种写法。"""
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
                    "grantable_secrets": ["github_pat_*", "tavily_api_key"],
                    "allowed_repo_hosts": ["github.com"],
                    "high_risk_tools": ["bash"],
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


async def test_options_expose_tools_and_credentials(client):
    http, _ = client
    response = await http.get("/api/v1/work-tokens/options")
    assert response.status_code == 200, response.text
    body = response.json()
    # 工具清单来自真实工具表，界面据此分组（`ask_user` 也在表里，但界面标为常开）。
    assert "now" in body["tools"] and "echo" in body["tools"]
    # 通配白名单不产生具体名字，只把已配置的那几把列出来；精确名即使没值也列。
    names = {item["name"] for item in body["credentials"]}
    assert "tavily_api_key" in names
    exact = next(item for item in body["credentials"] if item["name"] == "tavily_api_key")
    assert exact["configured"] is False
    assert exact["platform"] == "generic"


async def test_wildcard_grantable_secret_is_accepted(client):
    http, _ = client
    body = {
        "name": "带 PAT 的令牌",
        "enabled": True,
        "grants": {
            "tools": {"allow": ["read"], "deny": []},
            "fs": [{"root": "$workspace", "mode": "ro"}],
            "repos": [
                {
                    "remote": "github.com/acme/widgets",
                    "actions": ["read", "push"],
                    "branches": ["feat/*"],
                    "credential_secret": "github_pat_ci",
                }
            ],
            "network": {"mode": "none"},
        },
    }
    response = await http.post("/api/v1/work-tokens", json=body)
    assert response.status_code == 201, response.text
    assert response.json()["summary"]["repos"] == 1


async def test_secret_outside_wildcard_is_rejected(client):
    http, _ = client
    body = {
        "name": "越界凭证",
        "enabled": True,
        "grants": {
            "tools": {"allow": ["read"], "deny": []},
            "fs": [{"root": "$workspace", "mode": "ro"}],
            "repos": [
                {
                    "remote": "github.com/acme/widgets",
                    "actions": ["read"],
                    "branches": ["*"],
                    "credential_secret": "gitlab_pat_other",
                }
            ],
            "network": {"mode": "none"},
        },
    }
    response = await http.post("/api/v1/work-tokens", json=body)
    assert response.status_code == 400, response.text
    assert "grantable_secrets" in response.text


async def test_written_secret_shows_up_as_configured(client):
    """写进 secrets.yaml 的值在 options 里只体现为 configured=True（值不回显）。"""
    http, _ = client
    written = await http.put(
        "/api/v1/settings/secrets/github_pat_ci",
        json={"value": "ghp_secret_value_should_not_leak"},
    )
    assert written.status_code == 200, written.text
    assert "ghp_secret_value_should_not_leak" not in written.text

    response = await http.get("/api/v1/work-tokens/options")
    body = response.json()
    assert "ghp_secret_value_should_not_leak" not in response.text
    entry = next(item for item in body["credentials"] if item["name"] == "github_pat_ci")
    assert entry["configured"] is True
    assert entry["platform"] == "github"
    assert entry["pattern"] == "github_pat_*"
    # 通配项不会凭空造出没写过的名字。
    assert {item["name"] for item in body["credentials"]} == {"github_pat_ci", "tavily_api_key"}

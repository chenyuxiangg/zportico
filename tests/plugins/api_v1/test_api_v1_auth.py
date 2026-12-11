"""登录鉴权：API 拦截、Cookie、公网 Host 写入与登出。"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"

CONFIG = """\
root: {root}
data_dir: {root}/data
"""


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    config_path = tmp_path / "portico.yaml"
    config_path.write_text(CONFIG.format(root=tmp_path), encoding="utf-8")
    harness.kernel.config_path = config_path

    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(PLUGIN_DIR)
        plugin = sys.modules.get("portico_api_v1")
        if plugin is not None:
            plugin.reset_login_attempts()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787"
        ) as http:
            yield http, harness, config_path
    await harness.stop()


async def test_api_requires_login_and_cookie(client, monkeypatch):
    http, _, _ = client
    monkeypatch.setenv("PORTICO_AUTH_PASSWORD", "test-password")

    assert (await http.get("/api/v1/sessions")).status_code == 401

    status = (await http.get("/api/v1/auth/status")).json()
    assert status == {"enabled": True, "authenticated": False}

    bad = await http.post("/api/v1/auth/login", json={"password": "nope"})
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "unauthorized"

    ok = await http.post("/api/v1/auth/login", json={"password": "test-password"})
    assert ok.status_code == 200
    assert "portico_session" in http.cookies

    assert (await http.get("/api/v1/sessions")).status_code == 200
    status = (await http.get("/api/v1/auth/status")).json()
    assert status == {"enabled": True, "authenticated": True}

    logout = await http.post("/api/v1/auth/logout")
    assert logout.status_code == 200
    assert (await http.get("/api/v1/sessions")).status_code == 401


async def test_authenticated_request_can_write_settings_from_public_host(
    client, monkeypatch
):
    http, harness, config_path = client
    monkeypatch.setenv("PORTICO_AUTH_PASSWORD", "test-password")
    await http.post("/api/v1/auth/login", json={"password": "test-password"})

    root = str(config_path.parent)
    agent = (await http.get("/api/v1/settings/agent")).json()
    agent["allowed_roots"] = [root]
    agent["default_workspace"] = root
    resp = await http.put(
        "/api/v1/settings/agent",
        json={"agent": agent},
        headers={"host": "8.8.8.8:8787"},
    )
    assert resp.status_code == 200, resp.text
    assert harness.kernel.config.agent.allowed_roots == [root]


async def test_public_host_without_login_is_still_rejected(client, monkeypatch):
    http, _, _ = client
    monkeypatch.setenv("PORTICO_AUTH_PASSWORD", "test-password")
    resp = await http.get("/api/v1/settings", headers={"host": "8.8.8.8:8787"})
    assert resp.status_code == 401


async def test_login_rate_limit(client, monkeypatch):
    http, _, _ = client
    monkeypatch.setenv("PORTICO_AUTH_PASSWORD", "test-password")
    for _ in range(10):
        resp = await http.post("/api/v1/auth/login", json={"password": "nope"})
        assert resp.status_code == 401
    limited = await http.post("/api/v1/auth/login", json={"password": "nope"})
    assert limited.status_code == 429


async def test_auth_disabled_when_password_missing(client, monkeypatch):
    http, _, _ = client
    monkeypatch.delenv("PORTICO_AUTH_PASSWORD", raising=False)
    status = (await http.get("/api/v1/auth/status")).json()
    assert status == {"enabled": False, "authenticated": True}
    assert (await http.get("/api/v1/sessions")).status_code == 200

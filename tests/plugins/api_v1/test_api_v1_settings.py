"""契约测试：api.v1 的配置平面（`/settings`）。

三条底线：

1. 写进去的东西立刻生效（厂商表、别名、密钥）；
2. 校验不过时原文件不变，接口给 400;
3. 写设置只接受本机界面发来的请求——网关还没有鉴权。
"""

from __future__ import annotations

import stat
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"

CONFIG = """\
# 手写注释
root: {root}
data_dir: {root}/data
vendors:
  - provider: zhipu
    name: 智谱
    base_url: https://open.bigmodel.cn/api/paas/v4
    key: ${{secret:ZHIPUAI_API_KEY}}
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
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787"
        ) as http:
            yield http, harness, config_path
    await harness.stop()


# ---------- 读 ----------


async def test_settings_snapshot_is_redacted(client):
    http, _, config_path = client
    body = (await http.get("/api/v1/settings")).json()
    assert body["config_path"] == str(config_path)
    assert body["vendors"][0]["provider"] == "zhipu"
    assert body["vendors"][0]["key"] == "${secret:ZHIPUAI_API_KEY}"
    assert body["vendors"][0]["key_configured"] is False
    assert body["secrets"] == []
    assert "smart" in body["models"]


async def test_snapshot_never_contains_a_secret_value(client):
    http, _, _ = client
    await http.put("/api/v1/settings/secrets/ZHIPUAI_API_KEY", json={"value": "sk-secret"})
    body = (await http.get("/api/v1/settings")).json()
    assert "sk-secret" not in str(body)
    assert body["vendors"][0]["key_configured"] is True


# ---------- 写厂商 ----------


async def test_put_vendors_writes_and_takes_effect(client):
    http, harness, config_path = client
    response = await http.put(
        "/api/v1/settings/vendors",
        json={
            "vendors": [
                {
                    "provider": "zhipu",
                    "name": "智谱 GLM",
                    "base_url": "https://open.bigmodel.cn/api/paas/v4",
                    "key": "${secret:ZHIPUAI_API_KEY}",
                },
                {"provider": "deepseek", "base_url": "https://api.deepseek.com"},
            ]
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["write"]["backup"].endswith("portico.yaml.bak")
    assert [v.provider for v in harness.kernel.config.vendors] == ["zhipu", "deepseek"]
    assert "手写注释" not in config_path.read_text(encoding="utf-8")
    assert "手写注释" in config_path.with_name("portico.yaml.bak").read_text(encoding="utf-8")


async def test_invalid_vendors_return_400_and_change_nothing(client):
    http, _, config_path = client
    before = config_path.read_bytes()
    response = await http.put(
        "/api/v1/settings/vendors", json={"vendors": [{"provider": "zhipu"}]}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    assert config_path.read_bytes() == before


async def test_plaintext_key_in_vendor_is_rejected(client):
    http, _, config_path = client
    before = config_path.read_bytes()
    response = await http.put(
        "/api/v1/settings/vendors",
        json={"vendors": [{"provider": "zhipu", "base_url": "https://x", "key": "sk-plain"}]},
    )
    assert response.status_code == 400
    assert config_path.read_bytes() == before


# ---------- 写别名 ----------


async def test_put_models_takes_effect_immediately(client):
    http, harness, _ = client
    response = await http.put(
        "/api/v1/settings/models",
        json={
            "models": {"only": [{"provider": "zhipu", "model": "glm-4.7", "priority": 1}]},
            "routing": {"default": "only"},
        },
    )
    assert response.status_code == 200
    assert harness.kernel.registry.aliases() == ["only"]
    models = (await http.get("/api/v1/models")).json()
    assert models["default"] == "only"


async def test_invalid_models_return_400(client):
    http, _, _ = client
    response = await http.put("/api/v1/settings/models", json={"models": {"only": []}})
    assert response.status_code == 400


# ---------- 写密钥 ----------


async def test_put_secret_is_0600_and_never_echoed(client):
    http, harness, _ = client
    response = await http.put(
        "/api/v1/settings/secrets/ZHIPUAI_API_KEY", json={"value": "sk-secret"}
    )
    assert response.status_code == 200
    assert "sk-secret" not in response.text
    path = harness.kernel.config.base_dir / "secrets.yaml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert harness.kernel.secrets.get("ZHIPUAI_API_KEY") == "sk-secret"


async def test_delete_secret_removes_it(client):
    http, harness, _ = client
    await http.put("/api/v1/settings/secrets/A_KEY", json={"value": "sk-1"})
    response = await http.delete("/api/v1/settings/secrets/A_KEY")
    assert response.status_code == 200
    assert harness.kernel.secrets.get("A_KEY") is None


async def test_invalid_secret_name_returns_400(client):
    http, _, _ = client
    response = await http.put("/api/v1/settings/secrets/1BAD", json={"value": "sk-1"})
    assert response.status_code == 400


# ---------- 同源校验 ----------


async def test_non_loopback_host_is_refused(client):
    http, _, _ = client
    response = await http.put(
        "/api/v1/settings/vendors",
        json={"vendors": []},
        headers={"host": "192.168.1.20:8787"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "permission_denied"


async def test_cross_site_origin_is_refused(client):
    http, _, _ = client
    response = await http.put(
        "/api/v1/settings/vendors",
        json={"vendors": []},
        headers={"origin": "http://evil.example"},
    )
    assert response.status_code == 403


async def test_same_origin_is_accepted(client):
    http, _, _ = client
    response = await http.put(
        "/api/v1/settings/vendors",
        json={"vendors": []},
        headers={"origin": "http://127.0.0.1:8787"},
    )
    assert response.status_code == 200


async def test_local_cli_without_origin_is_accepted(client):
    """curl 不带 Origin：本地命令行要能用。"""
    http, _, _ = client
    response = await http.put("/api/v1/settings/vendors", json={"vendors": []})
    assert response.status_code == 200


async def test_reading_settings_needs_no_origin_check(client):
    http, _, _ = client
    response = await http.get("/api/v1/settings", headers={"host": "192.168.1.20:8787"})
    assert response.status_code == 200


async def test_apply_endpoint_is_available(client):
    http, _, _ = client
    response = await http.post("/api/v1/settings/apply")
    assert response.status_code == 200
    assert "aliases" in response.json()


# ---------- 配置原文预览 ----------


async def test_raw_endpoint_returns_the_file_text(client):
    http, _, config_path = client
    body = (await http.get("/api/v1/settings/raw", params={"file": "config"})).json()

    assert body["path"] == str(config_path)
    assert body["exists"] is True
    assert "手写注释" in body["text"]
    assert "${secret:ZHIPUAI_API_KEY}" in body["text"]


async def test_raw_endpoint_covers_models_file(client):
    http, _, _ = client
    body = (await http.get("/api/v1/settings/raw", params={"file": "models"})).json()
    assert "smart" in body["text"]


async def test_raw_endpoint_hides_plaintext_keys(client):
    """手写配置里的明文 key 不能顺着预览接口漏出去。"""
    http, _, config_path = client
    config_path.write_text(
        "root: /x\n"
        "vendors:\n"
        "  - provider: zhipu\n"
        "    key: sk-plaintext-leak\n"
        "plugins:\n"
        "  llm.litellm:\n"
        "    config:\n"
        "      api_keys:\n"
        "        openai: sk-another-leak\n",
        encoding="utf-8",
    )

    body = (await http.get("/api/v1/settings/raw", params={"file": "config"})).json()

    assert "sk-plaintext-leak" not in body["text"]
    assert "sk-another-leak" not in body["text"]
    assert body["redacted"] == 2


async def test_raw_endpoint_refuses_the_secrets_file(client):
    http, _, _ = client
    response = await http.get("/api/v1/settings/raw", params={"file": "secrets"})
    assert response.status_code == 400


async def test_raw_endpoint_needs_loopback(client):
    """原文比快照敏感（注释里可能有账号与端点），读也要过同源校验。"""
    http, _, _ = client
    response = await http.get(
        "/api/v1/settings/raw", params={"file": "config"}, headers={"host": "192.168.1.20:8787"}
    )
    assert response.status_code == 403


async def test_agent_settings_are_readable_and_read_only(client):
    """GET /settings/agent 给出 agent 段的只读视图，与内核默认值一致。"""
    http, harness, _ = client
    harness.kernel.config.agent.allowed_roots = ["/tmp/code"]
    harness.kernel.config.agent.default_workspace = "/tmp/code"
    harness.kernel.config.agent.allow_bash_sandbox = False
    harness.kernel.config.agent.bash_sandbox = "bwrap"
    harness.kernel.config.agent.worktrees_root = ".worktrees"
    harness.kernel.config.agent.subagent_model = "reasoning"
    data = (await http.get("/api/v1/settings/agent")).json()
    assert data["allowed_roots"] == ["/tmp/code"]
    assert data["default_workspace"] == "/tmp/code"
    assert data["allow_bash_sandbox"] is False
    assert data["bash_sandbox"] == "bwrap"
    assert data["sandbox_network"] is True
    assert data["worktrees_root"] == ".worktrees"
    # 单轮预算默认 22M（线上 202 个 turn 的 p95），不是 0=不限。
    assert data["max_turn_input_tokens"] == 22_000_000
    assert data["subagent_model"] == "reasoning"
    # 停滞看门狗已移除：接口不再暴露这两个阈值。
    assert "stall_reminder_rounds" not in data
    assert "stall_stop_rounds" not in data
    # 无进展熔断已降级为提醒：stop 阈值不再暴露。
    assert "no_progress_stop_rounds" not in data


async def test_put_agent_persists_subagent_model(client, tmp_path: Path):
    """子代理默认模型：设置页写的值落盘、去空白，并立刻被运行时读到。"""
    http, harness, config_path = client
    payload = {
        "allowed_roots": [str(tmp_path)],
        "default_workspace": str(tmp_path),
        "subagent_model": "  zhipu/glm-5.3  ",
    }
    resp = await http.put("/api/v1/settings/agent", json={"agent": payload})
    assert resp.status_code == 200, resp.text
    assert harness.kernel.config.agent.subagent_model == "zhipu/glm-5.3"

    data = (await http.get("/api/v1/settings/agent")).json()
    assert data["subagent_model"] == "zhipu/glm-5.3"
    assert "subagent_model: zhipu/glm-5.3" in config_path.read_text(encoding="utf-8")

    # 留空是合法值：回到「跟随 routing.default」。
    resp = await http.put(
        "/api/v1/settings/agent",
        json={"agent": {**payload, "subagent_model": "   "}},
    )
    assert resp.status_code == 200, resp.text
    assert harness.kernel.config.agent.subagent_model == ""
    assert (await http.get("/api/v1/settings/agent")).json()["subagent_model"] == ""


async def test_put_agent_writes_and_applies(client, tmp_path: Path):
    """设置页保存 agent 段：走唯一写入器，文件落盘、接口回读一致。"""
    http, harness, config_path = client
    payload = {
        "allowed_roots": [str(tmp_path)],
        "default_workspace": str(tmp_path),
        "worktrees_root": ".ade/worktrees",
        "allow_bash_sandbox": False,
        "bash_sandbox": "none",
        "sandbox_network": False,
        "approval_mode": "auto",
    }
    resp = await http.put("/api/v1/settings/agent", json={"agent": payload})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["write"]["path"] == str(config_path)
    assert body["write"]["backup"]
    # 生效：内核里的 agent 段同步换新，工具运行时按它判定审批
    assert harness.kernel.config.agent.approval_mode == "auto"

    data = (await http.get("/api/v1/settings/agent")).json()
    assert data["allowed_roots"] == [str(tmp_path)]
    assert data["allow_bash_sandbox"] is False
    assert data["bash_sandbox"] == "none"
    assert data["sandbox_network"] is False
    assert data["approval_mode"] == "auto"

    text = config_path.read_text(encoding="utf-8")
    assert "agent:" in text


async def test_put_agent_invalid_keeps_file(client, tmp_path: Path):
    http, _, config_path = client
    before = config_path.read_bytes()
    resp = await http.put(
        "/api/v1/settings/agent",
        json={
            "agent": {
                "allowed_roots": [str(tmp_path / "missing")],
                "default_workspace": "",
            }
        },
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_request"
    assert config_path.read_bytes() == before


async def test_put_agent_requires_local_origin(client, tmp_path: Path):
    http, _, _ = client
    resp = await http.put(
        "/api/v1/settings/agent",
        json={"agent": {"allowed_roots": [str(tmp_path)]}},
        headers={"origin": "https://evil.example"},
    )
    assert resp.status_code == 403


async def test_put_agent_persists_turn_budget(client, tmp_path: Path):
    """单轮预算可调：token 与费用两个阈值都落盘、立刻生效。"""
    http, harness, config_path = client
    payload = {
        "allowed_roots": [str(tmp_path)],
        "default_workspace": str(tmp_path),
        "max_turn_input_tokens": 1_500_000,
        "max_turn_cost": 2.5,
    }
    resp = await http.put("/api/v1/settings/agent", json={"agent": payload})
    assert resp.status_code == 200, resp.text
    assert harness.kernel.config.agent.max_turn_input_tokens == 1_500_000
    assert harness.kernel.config.agent.max_turn_cost == 2.5

    data = (await http.get("/api/v1/settings/agent")).json()
    assert data["max_turn_input_tokens"] == 1_500_000
    assert data["max_turn_cost"] == 2.5
    text = config_path.read_text(encoding="utf-8")
    assert "max_turn_input_tokens: 1500000" in text
    assert "max_turn_cost: 2.5" in text


async def test_put_agent_rejects_negative_budget(client, tmp_path: Path):
    http, harness, config_path = client
    before = config_path.read_bytes()
    resp = await http.put(
        "/api/v1/settings/agent",
        json={
            "agent": {
                "allowed_roots": [str(tmp_path)],
                "max_turn_input_tokens": -1,
            }
        },
    )
    assert resp.status_code == 400
    assert config_path.read_bytes() == before
    assert harness.kernel.config.agent.max_turn_input_tokens == 22_000_000


async def test_agent_deliverable_extensions_default_and_round_trip(client, tmp_path: Path):
    """产出卡片后缀：默认 9 种文档后缀，可改写并立刻生效。"""
    http, harness, config_path = client
    default = (await http.get("/api/v1/settings/agent")).json()["deliverable_extensions"]
    assert default == [
        ".html",
        ".docx",
        ".doc",
        ".ppt",
        ".pptx",
        ".md",
        ".xlsx",
        ".xls",
        ".svg",
    ]

    payload = {
        "allowed_roots": [str(tmp_path)],
        "default_workspace": str(tmp_path),
        # 大小写、缺前导点、重复项都该被规范化。
        "deliverable_extensions": ["PDF", ".pdf", " .Md ", ""],
    }
    resp = await http.put("/api/v1/settings/agent", json={"agent": payload})
    assert resp.status_code == 200, resp.text
    assert harness.kernel.config.agent.deliverable_extensions == [".pdf", ".md"]

    data = (await http.get("/api/v1/settings/agent")).json()
    assert data["deliverable_extensions"] == [".pdf", ".md"]
    text = config_path.read_text(encoding="utf-8")
    assert "deliverable_extensions:" in text

    # 空列表合法：不按后缀过滤。
    resp = await http.put(
        "/api/v1/settings/agent",
        json={"agent": {**payload, "deliverable_extensions": []}},
    )
    assert resp.status_code == 200, resp.text
    assert harness.kernel.config.agent.deliverable_extensions == []


async def test_put_agent_rejects_bad_deliverable_extension(client, tmp_path: Path):
    """后缀是白名单不是 glob：通配符、路径分隔符一律 400，且文件不变。"""
    http, harness, config_path = client
    before = config_path.read_bytes()
    for bad in ("*.md", "docs/md", ".", "a b"):
        resp = await http.put(
            "/api/v1/settings/agent",
            json={
                "agent": {
                    "allowed_roots": [str(tmp_path)],
                    "deliverable_extensions": [bad],
                }
            },
        )
        assert resp.status_code == 400, f"{bad}: {resp.text}"
        assert config_path.read_bytes() == before
    assert harness.kernel.config.agent.deliverable_extensions == [
        ".html",
        ".docx",
        ".doc",
        ".ppt",
        ".pptx",
        ".md",
        ".xlsx",
        ".xls",
        ".svg",
    ]


async def test_context_windows_can_be_written_per_model(client, tmp_path: Path):
    """按型号配窗口：写进去立刻生效（部署解析时补上 caps），并在 /models 里可见。"""
    http, harness, _ = client
    response = await http.put(
        "/api/v1/settings/models",
        json={
            "models": {
                "only": [
                    {"provider": "volcengine", "model": "deepseek-v4-1-flash-261017"}
                ]
            },
            "context_windows": {"volcengine/deepseek-v4-1-flash-261017": 262144},
        },
    )
    assert response.status_code == 200, response.text

    [deployment] = harness.kernel.registry.resolve("only")
    assert deployment.caps is not None and deployment.caps.context_window == 262144
    models = (await http.get("/api/v1/models")).json()
    assert models["context_windows"]["volcengine/deepseek-v4-1-flash-261017"] == 262144

    # 校验不过时原文件不变
    before = (tmp_path / "models.yaml").read_bytes()
    bad = await http.put(
        "/api/v1/settings/models",
        json={"models": {"only": [{"provider": "volcengine", "model": "x"}]},
              "context_windows": {"no-slash": 1000}},
    )
    assert bad.status_code == 400
    assert (tmp_path / "models.yaml").read_bytes() == before


async def test_web_settings_round_trip_and_effective_provider(client):
    """Web 搜索：读默认值、写配置落盘并重载 tools.web、密钥只报是否已配置。"""
    http, harness, config_path = client

    state = (await http.get("/api/v1/settings/web")).json()
    assert state["config"]["search_provider"] == "auto"
    assert state["config"]["searxng_url"] == ""
    assert state["effective_provider"] == "duckduckgo"  # 没有 key 时的兜底
    assert state["key_configured"] == {
        "tavily": False,
        "deepseek": False,
        "brave": False,
        "serper": False,
    }

    resp = await http.put(
        "/api/v1/settings/web",
        json={
            "web": {
                "search_provider": "tavily",
                "searxng_url": "",
                "max_results": 6,
                "timeout_s": 12,
            }
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["write"]["path"] == str(config_path)
    text = config_path.read_text(encoding="utf-8")
    assert "tools.web" in text
    assert "search_provider: tavily" in text

    state = (await http.get("/api/v1/settings/web")).json()
    assert state["config"]["search_provider"] == "tavily"
    assert state["config"]["max_results"] == 6
    assert state["effective_provider"] == "tavily"

    # auto + 有 Tavily 密钥 → 自动选中 tavily
    await http.put("/api/v1/settings/web", json={"web": {"search_provider": "auto"}})
    harness.kernel.secrets.set("tavily_api_key", "tvly-test")
    state = (await http.get("/api/v1/settings/web")).json()
    assert state["effective_provider"] == "tavily"
    assert state["key_configured"]["tavily"] is True


async def test_web_settings_rejects_bad_values(client):
    http, _, config_path = client
    before = config_path.read_text(encoding="utf-8")
    for payload in (
        {"search_provider": "google"},
        {"searxng_url": "ftp://x"},
        {"max_results": 0},
        {"timeout_s": 999},
        {"unknown_field": 1},
    ):
        resp = await http.put("/api/v1/settings/web", json={"web": payload})
        assert resp.status_code == 400, (payload, resp.text)
    assert config_path.read_text(encoding="utf-8") == before


async def test_web_settings_deepseek_provider(client):
    """DeepSeek Search API 进白名单；有 deepseek_api_key 时 auto 会选它。"""
    http, harness, _ = client
    resp = await http.put("/api/v1/settings/web", json={"web": {"search_provider": "deepseek"}})
    assert resp.status_code == 200, resp.text
    state = (await http.get("/api/v1/settings/web")).json()
    assert state["config"]["search_provider"] == "deepseek"
    assert state["config"]["deepseek_base_url"] == ""
    assert state["effective_provider"] == "deepseek"

    # 切回 auto：有 deepseek 密钥就自动选 deepseek（Tavily 没配时）
    await http.put("/api/v1/settings/web", json={"web": {"search_provider": "auto"}})
    harness.kernel.secrets.set("deepseek_api_key", "sk-test")
    state = (await http.get("/api/v1/settings/web")).json()
    assert state["effective_provider"] == "deepseek"
    assert state["key_configured"]["deepseek"] is True

    # 自定义基址要校验
    resp = await http.put(
        "/api/v1/settings/web", json={"web": {"deepseek_base_url": "not-a-url"}}
    )
    assert resp.status_code == 400

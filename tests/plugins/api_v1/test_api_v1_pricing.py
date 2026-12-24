"""契约测试：api.v1 的价目表与对账（`/pricing`、`/usage/reprice`、`/usage/snapshots`）。

四条底线：

1. 读：合并后的价目表带每字段来源、版本、币种，以及「注册表里有部署但没配价」的型号；
2. 写：落在 `budgets.yaml` 的 `pricing:` 段，改价不换版本给 400，写只接受本机来源；
3. 写成功之后 meter 真的按新价算钱（apply_settings 重载了 meter.sqlite）；
4. 对账：dry-run 不落快照，落库后快照与原账并排能看出差额；缺能力给 501。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
METER_DIR = REPO_ROOT / "plugins" / "meter_sqlite"
DB_NAME = "meter.db"

CONFIG = """\
root: {root}
data_dir: {root}/data
plugins:
  meter.sqlite:
    config:
      db_name: {db}
"""

BUDGETS = """\
# 手写注释：写价会冲掉它，备份里留着
pricing:
  fake/fake-model:
    input: 1.0
    output: 2.0
pricing_version: "2026-12-01"
"""


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    config_path = tmp_path / "portico.yaml"
    config_path.write_text(CONFIG.format(root=tmp_path, db=DB_NAME), encoding="utf-8")
    harness.kernel.config_path = config_path
    budgets = tmp_path / "budgets.yaml"
    budgets.write_text(BUDGETS, encoding="utf-8")
    harness.kernel.config.budgets_file = budgets

    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(METER_DIR, config={"db_name": DB_NAME})
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787"
        ) as http:
            yield http, harness, budgets
    await harness.stop()


async def _record(harness, request_id: str, *, input_tokens: int = 1000, output_tokens: int = 100):
    from portico.kernel.types import Usage, UsageRecord

    meter = harness.kernel.capabilities.get_from("meter.sqlite", "meter")
    await meter.record(
        UsageRecord(
            request_id=request_id,
            provider="fake",
            model="fake-model",
            usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens),
        )
    )
    return meter


# ---------- 读 ----------


async def test_get_pricing_merges_and_reports_layers(client):
    http, _, _ = client
    body = (await http.get("/api/v1/pricing")).json()

    assert body["version"] and body["price_version"].startswith(body["version"])
    assert body["currency"] == "CNY"
    assert body["has_tier_rules"] is True  # 内置表里有分时档
    # budgets.yaml 里的那一行按字段覆盖内置表（内置表没有 fake/fake-model）
    row = body["effective"]["fake/fake-model"]
    assert row["rates"]["input"] == 1.0
    assert row["rates"]["output"] == 2.0
    assert row["origins"] == {"input": "budgets", "output": "budgets"}
    # 内置行也在（界面要能看全表），来源标成 builtin
    builtin = next(key for key in body["effective"] if key.startswith("zhipu/"))
    assert "builtin" in body["effective"][builtin]["origins"].values()


async def test_get_pricing_lists_unpriced_deployments(client):
    http, harness, _ = client
    # 注册表里的 fake-model-2 / fake-small 没配价 → 单独列出来提示
    body = (await http.get("/api/v1/pricing")).json()
    assert "fake/fake-model-2" in body["unpriced"]
    assert "fake/fake-model" not in body["unpriced"]


async def test_get_pricing_reports_the_budgets_overlay(client):
    """界面要能区分「生效价」与「这份部署改了什么」（后者为空时不整份复制内置表）。"""
    http, _, _ = client
    body = (await http.get("/api/v1/pricing")).json()
    overlay = body["budgets"]
    assert overlay["exists"] is True
    assert overlay["version"] == "2026-12-01"
    assert set(overlay["pricing"]) == {"fake/fake-model"}


# ---------- 写 ----------


async def test_put_pricing_writes_budgets_and_takes_effect(client):
    http, harness, budgets = client
    response = await http.put(
        "/api/v1/pricing",
        json={
            "pricing": {"fake/fake-model": {"input": 10.0, "output": 100.0}},
            "version": "2026-12-25",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["write"]["changed"] is True
    assert body["write"]["path"] == str(budgets)
    assert "meter.sqlite" in body["applied"]["reloaded"]
    # 返回体直接带新价：界面不用再拉一次
    assert body["pricing"]["effective"]["fake/fake-model"]["rates"]["input"] == 10.0
    assert body["pricing"]["price_version"].startswith("2026-12-25")

    # 真的按新价算钱（meter 已重载，不是只写了文件）
    meter = await _record(harness, "r_after_price_change")
    rows = meter._conn.execute(
        "SELECT cost_usd FROM usage_events WHERE request_id = 'r_after_price_change'"
    ).fetchall()
    # 1000×10 + 100×100 = 20000 / 1e6
    assert rows[0][0] == pytest.approx(0.02)


async def test_put_pricing_keeps_file_when_version_not_bumped(client):
    http, _, budgets = client
    before = budgets.read_bytes()
    response = await http.put(
        "/api/v1/pricing",
        json={"pricing": {"fake/fake-model": {"input": 10.0, "output": 2.0}}},
    )
    assert response.status_code == 400
    assert "pricing_version" in response.json()["error"]["message"]
    assert budgets.read_bytes() == before


async def test_put_pricing_rejects_bad_shape(client):
    http, _, budgets = client
    before = budgets.read_bytes()
    response = await http.put(
        "/api/v1/pricing",
        json={"pricing": {"no-slash": {"input": 1.0}}, "version": "2026-12-26"},
    )
    assert response.status_code == 400
    assert "provider/model" in response.json()["error"]["message"]
    assert budgets.read_bytes() == before


async def test_put_pricing_requires_local_origin(client):
    http, _, budgets = client
    response = await http.put(
        "/api/v1/pricing",
        json={"pricing": {}, "version": "2026-12-26"},
        headers={"host": "192.168.1.20:8787"},
    )
    assert response.status_code == 403
    assert budgets.exists()


async def test_put_pricing_can_clear_overrides(client):
    http, _, budgets = client
    response = await http.put("/api/v1/pricing", json={"pricing": {}})
    assert response.status_code == 200
    text = budgets.read_text(encoding="utf-8")
    assert "pricing:" not in text
    assert "pricing_version" not in text


# ---------- 对账 ----------


async def test_reprice_dry_run_previews_without_writing(client):
    http, harness, _ = client
    await _record(harness, "r_dry")
    response = await http.post("/api/v1/usage/reprice", json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["dry_run"] is True
    assert body["scanned"] == 1
    assert body["written"] == 0
    assert body["cost_after"] == pytest.approx(0.0012)  # 1000×1 + 100×2 = 1200 / 1e6
    # dry-run 不落快照
    snapshots = (await http.get("/api/v1/usage/snapshots")).json()
    assert snapshots["items"] == []


async def test_reprice_commits_snapshots_and_shows_them_side_by_side(client):
    http, harness, _ = client
    await _record(harness, "r_live")
    committed = (
        await http.post("/api/v1/usage/reprice", json={"dry_run": False})
    ).json()
    assert committed["written"] == 1

    body = (await http.get("/api/v1/usage/snapshots")).json()
    assert body["currency"] == "CNY"
    item = body["items"][0]
    assert item["request_id"] == "r_live"
    assert item["model"] == "fake-model"
    # 原账与新快照并排：价格没变时差额为 0
    assert item["cost_before"] == pytest.approx(committed["cost_after"])
    assert item["delta"] == pytest.approx(0.0)
    assert item["price_version_before"] == item["price_version"]


async def test_reprice_requires_local_origin(client):
    http, _, _ = client
    response = await http.post(
        "/api/v1/usage/reprice", json={}, headers={"host": "192.168.1.20:8787"}
    )
    assert response.status_code == 403


async def test_pricing_endpoints_report_501_without_meter(client):
    http, harness, _ = client
    harness.kernel.capabilities.revoke_plugin("meter.sqlite")
    for response in (
        await http.get("/api/v1/pricing"),
        await http.put("/api/v1/pricing", json={"pricing": {}}),
        await http.post("/api/v1/usage/reprice", json={}),
        await http.get("/api/v1/usage/snapshots"),
    ):
        assert response.status_code == 501, response.text
        assert response.json()["error"]["code"] == "not_implemented"

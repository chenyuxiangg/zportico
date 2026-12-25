from __future__ import annotations

import importlib
import os
import sqlite3
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from helpers import make_rc, make_request

from portico.kernel.harness import PluginHarness
from portico.kernel.plugins import PluginState
from portico.kernel.storage import _split_sql, migrate
from portico.kernel.types import StreamEvent, Usage, UsageRecord

# LiteLLM 导入时会联网拉价格表；测试里强制走本地映射
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
try:  # 预热分词器：插件在后台线程里导入它，测试先导入就不用等
    importlib.import_module("litellm")
except Exception:  # noqa: BLE001
    pass

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "meter_sqlite"
SHANGHAI = ZoneInfo("Asia/Shanghai")
DB_NAME = "meter.db"

PRICING = {
    "fake/fake-model": {
        "input": 3.0,
        "output": 15.0,
        "cached_read": 0.3,
        "cached_write": 3.75,
    }
}


def _plugin_module() -> Any:
    """拿到插件入口模块（内核加载后 sys.modules 里就有它）。"""
    if str(PLUGIN_DIR) not in sys.path:
        sys.path.insert(0, str(PLUGIN_DIR))
    return importlib.import_module("portico_meter_sqlite")


def _meter(harness: PluginHarness) -> Any:
    meter = harness.kernel.capabilities.get_from("meter.sqlite", "meter")
    assert meter is not None
    return meter


def _rows(harness: PluginHarness, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """直接读库（插件停用后连接已关闭，用独立连接查）。"""
    conn = sqlite3.connect(harness.kernel.storage.sqlite_path(DB_NAME))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


def _book_version() -> str:
    """内置价目表声明的版本号（meter 在配置没写 price_version 时用它）。"""
    import yaml

    path = Path(__file__).resolve().parents[3] / "src" / "portico" / "kernel" / "pricing_book.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    book = document.get("pricing_book") or {}
    version = str(book.get("version") or "")
    # 价目表里有 tiers/peak 时，price_version 会把分档规则版本也编码进去。
    tier_version = str(book.get("tier_version") or "")
    if not tier_version:
        return version
    return f"{version}+tier.{tier_version}" if version else f"tier.{tier_version}"


@pytest.fixture
async def make_meter(make_harness):
    """起一个内核并装上 meter.sqlite；用法：async with make_meter(**config) as h。"""

    @asynccontextmanager
    async def _make(**config: Any) -> AsyncIterator[PluginHarness]:
        harness = make_harness()
        await harness.start()
        try:
            record = await harness.load(PLUGIN_DIR, config=config)
            assert record.state is PluginState.ACTIVE
            yield harness
        finally:
            await harness.stop()

    return _make


async def test_migration_is_idempotent(make_meter):
    async with make_meter(db_name=DB_NAME) as h:
        tables = {
            row["name"]
            for row in _rows(h, "SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {"usage_events", "usage_daily"} <= tables

        conn = sqlite3.connect(h.kernel.storage.sqlite_path(DB_NAME))
        try:
            assert migrate(conn, "meter.sqlite", PLUGIN_DIR / "migrations") == []
        finally:
            conn.close()
        applied = _rows(
            h, "SELECT COUNT(*) AS n FROM _portico_migrations WHERE plugin_id = 'meter.sqlite'"
        )
        assert applied[0]["n"] == len(list((PLUGIN_DIR / "migrations").glob("*.sql")))


async def test_completed_cancelled_and_failed_are_all_recorded(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        req = make_request(id="req_ok", model="smart")
        events = [ev async for ev in h.kernel.stream_chat(req, make_rc(request_id="req_ok"))]
        assert any(ev.type == "end" for ev in events)
        await h.kernel.drain()

        # 中途取消：关闭生成器上游就被取消，但已产生的部分照样记账
        h.fake_llm.delay = 0.05
        agen = h.kernel.stream_chat(
            make_request(id="req_cancel", model="smart"), make_rc(request_id="req_cancel")
        )
        await agen.__anext__()
        await agen.aclose()
        await h.kernel.drain()

        h.fake_llm.error = RuntimeError("boom")
        resp = await h.kernel.complete_chat(
            make_request(id="req_fail", model="smart"), make_rc(request_id="req_fail")
        )
        assert resp.status == "failed"

        rows = _rows(h, "SELECT request_id, status FROM usage_events ORDER BY request_id")
        assert {row["request_id"]: row["status"] for row in rows} == {
            "req_ok": "completed",
            "req_cancel": "cancelled",
            "req_fail": "failed",
        }


async def test_cost_formula_accounts_cached_and_cache_write(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING, price_version="2026-01") as h:
        meter = _meter(h)
        await meter.record(
            UsageRecord(
                request_id="r1",
                provider="fake",
                model="fake-model",
                alias="smart",
                usage=Usage(
                    input_tokens=1000,
                    output_tokens=200,
                    cached_tokens=400,
                    cache_write_tokens=100,
                ),
            )
        )
        await meter.record(
            UsageRecord(
                request_id="r2",
                provider="fake",
                model="fake-model",
                alias="smart",
                usage=Usage(
                    input_tokens=1000,
                    output_tokens=200,
                    reasoning_tokens=50,
                    cached_tokens=400,
                    cache_write_tokens=100,
                ),
            )
        )
        rows = _rows(
            h, "SELECT request_id, cost_usd, price_version FROM usage_events ORDER BY request_id"
        )
        # (1000-400)*3 + 400*0.3 + 100*3.75 + 200*15
        assert rows[0]["cost_usd"] == pytest.approx(0.005295)
        # 推理 token 计入输出：(1000-400)*3 + 400*0.3 + 100*3.75 + (200+50)*15
        assert rows[1]["cost_usd"] == pytest.approx(0.006045)
        assert all(row["price_version"] == "2026-01" for row in rows)


async def test_missing_price_keeps_cost_empty_but_records_price_version(make_meter):
    async with make_meter(db_name=DB_NAME, price_version="2026-01") as h:
        meter = _meter(h)
        await meter.record(
            UsageRecord(
                request_id="r1",
                provider="fake",
                model="unknown-model",
                usage=Usage(input_tokens=10, output_tokens=2),
            )
        )
        row = _rows(h, "SELECT cost_usd, price_version FROM usage_events")[0]
        assert row["cost_usd"] is None
        assert row["price_version"] == "2026-01"


async def test_estimate_fallback_marks_source_as_estimated(make_meter):
    async with make_meter(db_name=DB_NAME) as h:
        h.fake_llm.script = [
            StreamEvent(type="start", model="fake-model", provider="fake"),
            StreamEvent(type="text.delta", index=0, text="你好世界"),
            StreamEvent(type="end", finish_reason="stop"),
        ]
        req = make_request(id="req_est", model="smart")
        [ev async for ev in h.kernel.stream_chat(req, make_rc(request_id="req_est"))]
        await h.kernel.drain()

        row = _rows(h, "SELECT usage_source, input_tokens, output_tokens FROM usage_events")[0]
        assert row["usage_source"] == "estimated"
        assert row["input_tokens"] > 0
        assert row["output_tokens"] > 0


async def test_estimate_can_be_disabled(make_meter):
    async with make_meter(db_name=DB_NAME, estimate=False) as h:
        h.fake_llm.script = [
            StreamEvent(type="start", model="fake-model", provider="fake"),
            StreamEvent(type="text.delta", index=0, text="你好世界"),
            StreamEvent(type="end", finish_reason="stop"),
        ]
        req = make_request(id="req_noest", model="smart")
        [ev async for ev in h.kernel.stream_chat(req, make_rc(request_id="req_noest"))]
        await h.kernel.drain()

        row = _rows(h, "SELECT usage_source, input_tokens, output_tokens FROM usage_events")[0]
        assert row["usage_source"] == "provider"
        assert row["input_tokens"] == 0
        assert row["output_tokens"] == 0


def test_rough_token_count_fallback_rule():
    module = _plugin_module()
    assert module.rough_token_count("你好世界") == 4  # CJK 逐字 1 token
    assert module.rough_token_count("abcdefgh") == 2  # ASCII 每 4 字符 1 token
    assert module.rough_token_count("") == 0


async def test_daily_summary_is_maintained_incrementally(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        for index in range(3):
            await meter.record(
                UsageRecord(
                    request_id=f"r{index}",
                    provider="fake",
                    model="fake-model",
                    alias="smart",
                    client="script",
                    task_id="task-1",
                    usage=Usage(input_tokens=100, output_tokens=10, cached_tokens=5),
                    status="completed" if index < 2 else "failed",
                    ttft_ms=100 + index,
                    latency_ms=200 + index,
                )
            )
        daily = _rows(h, "SELECT * FROM usage_daily")
        assert len(daily) == 1
        row = daily[0]
        assert row["requests"] == 3
        assert row["input_tokens"] == 300
        assert row["output_tokens"] == 30
        assert row["cached_tokens"] == 15
        assert row["errors"] == 1
        assert row["avg_ttft_ms"] == pytest.approx(101.0)
        assert row["p95_latency_ms"] == pytest.approx(202.0)
        # 每条 (100-5)*3 + 5*0.3 + 10*15 = 436.5 → 0.0004365，三条累加
        assert row["cost_usd"] == pytest.approx(0.0013095)

        daily_rows = await meter.daily()
        assert len(daily_rows) == 1
        assert daily_rows[0]["requests"] == 3
        assert daily_rows[0]["task_id"] == "task-1"


async def test_duplicate_request_id_is_not_counted_twice(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        record = UsageRecord(
            request_id="same",
            provider="fake",
            model="fake-model",
            usage=Usage(input_tokens=10, output_tokens=1),
        )
        await meter.record(record)
        await meter.record(record)

        assert len(_rows(h, "SELECT * FROM usage_events")) == 1
        daily = _rows(h, "SELECT * FROM usage_daily")[0]
        assert daily["requests"] == 1
        assert daily["input_tokens"] == 10
        # 主键列用空串占位（SQLite 的唯一索引把 NULL 视为互不相等），对外读回 None
        assert daily["alias"] == ""
        assert (await meter.daily())[0]["alias"] is None


async def test_daily_summary_survives_plugin_restart(make_harness):
    """插件重启后要接上原来的分组状态，不能把日汇总记成两条。"""
    first = make_harness()
    await first.start()
    try:
        await first.load(PLUGIN_DIR, config={"db_name": DB_NAME, "pricing": PRICING})
        await _meter(first).record(
            UsageRecord(
                request_id="r1",
                provider="fake",
                model="fake-model",
                alias="smart",
                usage=Usage(input_tokens=100, output_tokens=10),
                ttft_ms=100,
                latency_ms=200,
            )
        )
    finally:
        await first.stop()

    second = make_harness()
    await second.start()
    try:
        await second.load(PLUGIN_DIR, config={"db_name": DB_NAME, "pricing": PRICING})
        await _meter(second).record(
            UsageRecord(
                request_id="r2",
                provider="fake",
                model="fake-model",
                alias="smart",
                usage=Usage(input_tokens=100, output_tokens=10),
                ttft_ms=300,
                latency_ms=400,
            )
        )
        daily = _rows(second, "SELECT * FROM usage_daily")
        assert len(daily) == 1
        assert daily[0]["requests"] == 2
        assert daily[0]["input_tokens"] == 200
        assert daily[0]["avg_ttft_ms"] == pytest.approx(200.0)
        assert daily[0]["p95_latency_ms"] == pytest.approx(400.0)
    finally:
        await second.stop()


async def test_pricing_can_come_from_budgets_file(make_harness, tmp_path):
    budgets = tmp_path / "budgets.yaml"
    budgets.write_text(
        "pricing:\n"
        "  fake/fake-model: {input: 3.0, output: 15.0}\n"
        "  fake/other-model: {input: 1.0, output: 2.0}\n",
        encoding="utf-8",
    )
    harness = make_harness()
    harness.kernel.config.budgets_file = budgets
    await harness.start()
    try:
        await harness.load(
            PLUGIN_DIR,
            config={"db_name": DB_NAME, "pricing": {"fake/fake-model": {"output": 20.0}}},
        )
        meter = _meter(harness)
        await meter.record(
            UsageRecord(
                request_id="r1",
                provider="fake",
                model="fake-model",
                usage=Usage(input_tokens=1000, output_tokens=100),
            )
        )
        await meter.record(
            UsageRecord(
                request_id="r2",
                provider="fake",
                model="other-model",
                usage=Usage(input_tokens=1000, output_tokens=100),
            )
        )
        rows = _rows(harness, "SELECT request_id, cost_usd FROM usage_events ORDER BY request_id")
        # 插件配置覆盖同名键：1000*3 + 100*20 = 5000
        assert rows[0]["cost_usd"] == pytest.approx(0.005)
        # budgets.yaml 里的另一条价格照常生效：1000*1 + 100*2 = 1200
        assert rows[1]["cost_usd"] == pytest.approx(0.0012)
    finally:
        await harness.stop()


async def test_meter_capability_can_be_bound_to_the_plugin(make_harness):
    harness = make_harness(capabilities={"meter": "meter.sqlite"})
    await harness.start()
    try:
        await harness.load(PLUGIN_DIR, config={"db_name": DB_NAME})
        meter = harness.kernel.capabilities.get("meter")
        assert meter is not None
        assert meter is harness.kernel.capabilities.get_from("meter.sqlite", "meter")
    finally:
        await harness.stop()


async def test_usage_recorded_event_is_published(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        seen: list[tuple[str, dict[str, Any]]] = []

        async def handler(name: str, payload: dict[str, Any]) -> None:
            seen.append((name, payload))

        h.kernel.events.subscribe("usage.recorded", handler)
        meter = _meter(h)
        await meter.record(
            UsageRecord(
                request_id="r1",
                provider="fake",
                model="fake-model",
                usage=Usage(input_tokens=10, output_tokens=1),
            )
        )

        assert len(seen) == 1
        name, payload = seen[0]
        assert name == "usage.recorded"
        assert payload["request_id"] == "r1"
        assert payload["provider"] == "fake"
        assert payload["model"] == "fake-model"
        assert payload["usage"]["input_tokens"] == 10


async def test_query_filters_and_summary_aggregation(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        await meter.record(
            UsageRecord(
                request_id="a1",
                provider="fake",
                model="fake-model",
                alias="smart",
                client="script",
                task_id="t1",
                usage=Usage(input_tokens=100, output_tokens=10),
                status="completed",
                ttft_ms=120,
            )
        )
        await meter.record(
            UsageRecord(
                request_id="a2",
                provider="fake",
                model="other-model",
                alias="cheap",
                client="web",
                task_id="t2",
                usage=Usage(input_tokens=50, output_tokens=5),
                status="failed",
                ttft_ms=80,
            )
        )

        assert [row["request_id"] for row in await meter.query(alias="smart")] == ["a1"]
        assert [row["request_id"] for row in await meter.query(status="failed")] == ["a2"]
        assert [row["request_id"] for row in await meter.query(task_id="t2")] == ["a2"]
        assert [row["request_id"] for row in await meter.query(model="fake-model")] == ["a1"]
        assert len(await meter.query(limit=1)) == 1
        assert len(await meter.query(since="7d")) == 2
        assert len(await meter.query(since="2999-01-01")) == 0

        summary = await meter.summary(group_by="model")
        assert summary["group_by"] == "model"
        assert summary["totals"]["requests"] == 2
        assert summary["totals"]["errors"] == 1
        assert summary["totals"]["input_tokens"] == 150
        assert summary["totals"]["output_tokens"] == 15
        assert summary["totals"]["avg_ttft_ms"] == pytest.approx(100.0)
        groups = {group["key"]: group for group in summary["groups"]}
        assert groups["fake-model"]["requests"] == 1
        assert groups["other-model"]["requests"] == 1

        by_alias = await meter.summary(group_by="alias")
        assert {group["key"] for group in by_alias["groups"]} == {"smart", "cheap"}
        by_task = await meter.summary(group_by="task")
        assert {group["key"] for group in by_task["groups"]} == {"t1", "t2"}
        by_day = await meter.summary(group_by="day")
        assert len(by_day["groups"]) == 1

        with pytest.raises(ValueError):
            await meter.summary(group_by="nope")


async def test_end_to_end_stream_chat_records_usage(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        req = make_request(
            id="req_e2e",
            model="smart",
            metadata={"task_id": "task-9", "node_id": "node-3"},
        )
        rc = make_rc(request_id="req_e2e", client="claude-code", endpoint="chat.completions")
        [ev async for ev in h.kernel.stream_chat(req, rc)]
        await h.kernel.drain()

        row = _rows(h, "SELECT * FROM usage_events")[0]
        assert row["request_id"] == "req_e2e"
        assert row["status"] == "completed"
        assert row["client"] == "claude-code"
        assert row["endpoint"] == "chat.completions"
        assert row["task_id"] == "task-9"
        assert row["node_id"] == "node-3"
        assert row["alias"] == "smart"
        assert row["provider"] == "fake"
        assert row["model"] == "fake-model"
        assert row["usage_source"] == "provider"
        assert row["input_tokens"] == 10
        assert row["output_tokens"] == 2
        assert row["cost_usd"] == pytest.approx(0.00006)
        # 没显式配 price_version 时用内置价目表的版本（改价后历史账能按版本核对）
        assert row["price_version"] == _book_version()


async def test_cancelled_stream_is_recorded_after_drain(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        h.fake_llm.delay = 0.05
        agen = h.kernel.stream_chat(
            make_request(id="req_cancel", model="smart"), make_rc(request_id="req_cancel")
        )
        await agen.__anext__()
        await agen.aclose()
        await h.kernel.drain()

        row = _rows(h, "SELECT * FROM usage_events")[0]
        assert row["request_id"] == "req_cancel"
        assert row["status"] == "cancelled"


async def test_disabled_plugin_does_not_break_chat(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        req = make_request(id="req_before", model="smart")
        [ev async for ev in h.kernel.stream_chat(req, make_rc(request_id="req_before"))]
        await h.kernel.drain()
        assert len(_rows(h, "SELECT * FROM usage_events")) == 1

        await h.kernel.disable_plugin("meter.sqlite")

        req = make_request(id="req_after", model="smart")
        events = [ev async for ev in h.kernel.stream_chat(req, make_rc(request_id="req_after"))]
        await h.kernel.drain()
        assert any(ev.type == "end" for ev in events)

        rows = _rows(h, "SELECT request_id FROM usage_events")
        assert [row["request_id"] for row in rows] == ["req_before"]


async def test_cost_is_written_back_with_configured_currency(make_meter):
    """成本要写回响应（turn 卡片读它），并且带币种——账单不能只显示 $。"""
    async with make_meter(db_name=DB_NAME, pricing=PRICING, currency="CNY") as h:
        completed: list[dict[str, Any]] = []
        h.kernel.events.subscribe("llm.completed", lambda name, payload: completed.append(payload))
        req = make_request(id="req_cost", model="smart")
        [ev async for ev in h.kernel.stream_chat(req, make_rc(request_id="req_cost"))]
        await h.kernel.drain()

        usage = completed[0]["usage"]
        # 10 输入 × 3 + 2 输出 × 15 = 6e-05（单位：每 1M token）
        assert usage["cost_usd"] == pytest.approx(0.00006)
        assert usage["cost_currency"] == "CNY"

        summary = await _meter(h).summary()
        assert summary["totals"]["currency"] == "CNY"
        rows = _rows(h, "SELECT cost_usd FROM usage_events")
        assert rows[0]["cost_usd"] == pytest.approx(0.00006)


async def test_currency_defaults_to_the_pricing_book(make_meter):
    """不配 currency 时跟内置价目表走（当前是 CNY），不是硬编码的 USD。"""
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        assert _meter(h).currency == "CNY"
        summary = await _meter(h).summary()
        assert summary["totals"]["currency"] == "CNY"


async def test_currency_can_be_overridden_to_usd(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING, currency="USD") as h:
        assert _meter(h).currency == "USD"


# ---------- 内置价目表（P0：让钱算出来） ----------


async def test_builtin_pricing_book_prices_known_model(make_meter):
    """没配任何 pricing 也能算出钱：内置价目表兜底，币种/版本跟着表走。"""
    async with make_meter(db_name=DB_NAME) as h:
        meter = _meter(h)
        await meter.record(
            UsageRecord(
                request_id="r_book",
                provider="zhipu",
                model="glm-4.7",
                usage=Usage(input_tokens=1000, output_tokens=100),
            )
        )
        row = _rows(h, "SELECT cost_usd, cost_currency, price_version FROM usage_events")[0]
        # glm-4.7：输入 2 元 / 输出 8 元（每 1M token）→ (1000*2 + 100*8)/1e6
        assert row["cost_usd"] == pytest.approx(0.0028)
        assert row["cost_currency"] == "CNY"
        assert row["price_version"] == _book_version()


def test_builtin_book_prices_volcengine_ark_flash() -> None:
    """火山方舟 deepseek-v4-1-flash：闲时价 = DeepSeek 官方 flash，高峰整行 ×2。

    方舟价目表里「DeepSeek-V4.1-Flash」按 空闲/高峰 两段挂牌（1.00 / 0.02 / 4.00 与
    2.00 / 0.04 / 8.00 元），与 DeepSeek 官方 deepseek-flash 的空闲价一致。这里把
    「一行价目 = flash 基础价 + 同一条 peak 规则」钉死，以后谁抄错那行（方舟表里还有个
    3.00 / 0.10 / 9.00 的「DeepSeek-V4-Flash正式版」）会立刻失败。
    """
    module = _plugin_module()
    book = module.load_pricing({}, None)
    ark = book.models["volcengine/deepseek-v4-1-flash-261017"]
    flash = book.models["deepseek/deepseek-chat"]
    assert (ark.input, ark.output, ark.cached_read, ark.cached_write) == (
        flash.input,
        flash.output,
        flash.cached_read,
        flash.cached_write,
    )
    assert (ark.input, ark.output, ark.cached_read) == (1.0, 4.0, 0.02)
    assert ark.cached_write == 0.0  # 厂商不收缓存写，显式写 0 而不是省略
    assert ark.peak is not None and ark.peak.factor == 2.0
    assert "火山方舟" in ark.source  # 出处留在表里，排查时能看出依据

    # 2026-12-24 是周四：北京 10:00 在高峰窗口里，整行翻倍
    peak = ark.resolve(None, datetime(2026, 12, 24, 10, 0, tzinfo=SHANGHAI))
    assert (peak.input, peak.output, peak.cached_read) == (2.0, 8.0, 0.04)
    # 北京 22:00 是闲时，落回基础价
    idle = ark.resolve(None, datetime(2026, 12, 24, 22, 0, tzinfo=SHANGHAI))
    assert (idle.input, idle.output, idle.cached_read) == (1.0, 4.0, 0.02)


async def test_peak_hours_double_the_recorded_cost(make_meter):
    """记账时按记录自己的 ts 判时段：同一份用量，高峰算出来正好是闲时的两倍。"""
    async with make_meter(db_name=DB_NAME) as h:
        meter = _meter(h)
        for request_id, moment in (
            ("r_ark_peak", datetime(2026, 12, 24, 2, 0, tzinfo=UTC)),  # 北京 10:00（周四）
            ("r_ark_idle", datetime(2026, 12, 24, 14, 0, tzinfo=UTC)),  # 北京 22:00
        ):
            await meter.record(
                UsageRecord(
                    request_id=request_id,
                    ts=moment,
                    provider="volcengine",
                    model="deepseek-v4-1-flash-261017",
                    usage=Usage(input_tokens=1000, output_tokens=100),
                )
            )
        costs = {
            row["request_id"]: row["cost_usd"]
            for row in _rows(h, "SELECT request_id, cost_usd FROM usage_events")
        }
        # 闲时：(1000*1 + 100*4)/1e6；高峰整行 ×2
        assert costs["r_ark_idle"] == pytest.approx(0.0014)
        assert costs["r_ark_peak"] == pytest.approx(0.0028)
        assert costs["r_ark_peak"] == pytest.approx(costs["r_ark_idle"] * 2)


async def test_free_model_costs_zero_not_null(make_meter):
    """官方标免费的型号是 0，不是「没配价」——两者在界面与汇总里必须能分辨。"""
    async with make_meter(db_name=DB_NAME) as h:
        meter = _meter(h)
        await meter.record(
            UsageRecord(
                request_id="r_free",
                provider="zhipu",
                model="glm-4.7-flash",
                usage=Usage(input_tokens=1000, output_tokens=100),
            )
        )
        row = _rows(h, "SELECT cost_usd, cost_currency FROM usage_events")[0]
        assert row["cost_usd"] == 0
        summary = await meter.summary()
        assert summary["totals"]["cost_usd"] == 0
        assert summary["totals"]["unpriced_requests"] == 0


async def test_unpriced_model_keeps_null_and_is_counted(make_meter):
    """没配价的型号：cost 留 NULL、汇总返回 NULL 并记 unpriced_requests，不能变 0。"""
    async with make_meter(db_name=DB_NAME) as h:
        meter = _meter(h)
        await meter.record(
            UsageRecord(
                request_id="r_unknown",
                provider="fake",
                model="mystery-model",
                usage=Usage(input_tokens=10, output_tokens=2),
            )
        )
        await meter.record(
            UsageRecord(
                request_id="r_paid",
                provider="zhipu",
                model="glm-4.7",
                usage=Usage(input_tokens=1000, output_tokens=100),
            )
        )
        rows = _rows(h, "SELECT request_id, cost_usd, cost_currency FROM usage_events")
        by_id = {row["request_id"]: row for row in rows}
        assert by_id["r_unknown"]["cost_usd"] is None
        assert by_id["r_unknown"]["cost_currency"] is None

        summary = await meter.summary()
        # 部分有价 → 有价之和，另记未计价条数（不把 NULL 当 0 加进去）
        assert summary["totals"]["cost_usd"] == pytest.approx(0.0028)
        assert summary["totals"]["unpriced_requests"] == 1
        group = next(g for g in summary["groups"] if g["key"] == "mystery-model")
        assert group["cost_usd"] is None
        assert group["unpriced_requests"] == 1


async def test_daily_summary_does_not_turn_null_cost_into_zero(make_meter):
    """日汇总同样 NULL 传播：全未计价 → NULL；免费 → 0。"""
    async with make_meter(db_name=DB_NAME) as h:
        meter = _meter(h)
        await meter.record(
            UsageRecord(
                request_id="r_u1",
                provider="fake",
                model="mystery-model",
                alias="smart",
                usage=Usage(input_tokens=10, output_tokens=2),
            )
        )
        await meter.record(
            UsageRecord(
                request_id="r_u2",
                provider="fake",
                model="mystery-model",
                alias="smart",
                usage=Usage(input_tokens=20, output_tokens=4),
            )
        )
        daily = _rows(h, "SELECT cost_usd, unpriced_requests FROM usage_daily")[0]
        assert daily["cost_usd"] is None
        assert daily["unpriced_requests"] == 2

        await meter.record(
            UsageRecord(
                request_id="r_free",
                provider="zhipu",
                model="glm-4.7-flash",
                alias="fast",
                usage=Usage(input_tokens=100, output_tokens=10),
            )
        )
        free = _rows(
            h, "SELECT cost_usd, unpriced_requests FROM usage_daily WHERE alias = 'fast'"
        )[0]
        assert free["cost_usd"] == 0
        assert free["unpriced_requests"] == 0


def test_pricing_merges_by_field_across_three_layers(tmp_path):
    """三层覆盖按字段合并：内置表 < budgets.yaml < 插件配置，只改写的字段。"""
    module = _plugin_module()
    budgets = tmp_path / "budgets.yaml"
    budgets.write_text(
        "pricing:\n  zhipu/glm-4.7: {output: 99.0}\n",
        encoding="utf-8",
    )
    book = module.load_pricing({"zhipu/glm-4.7": {"cached_read": 7.0}}, budgets)
    price = book.models["zhipu/glm-4.7"]
    assert price.input == pytest.approx(2.0)  # 内置表
    assert price.output == pytest.approx(99.0)  # budgets.yaml 覆盖
    assert price.cached_read == pytest.approx(7.0)  # 插件配置覆盖
    assert price.source  # 出处留在表里，排查时能看出依据
    assert book.version == _book_version().split("+tier.")[0]  # 版本号跟内置表走，不硬编码日期
    assert book.combined_version() == _book_version()  # 分档规则版本拼进 price_version
    assert book.tier_version  # 带 tiers/peak 的价目表必须写规则版本
    assert book.currency == "CNY"
    assert book.exchange_rates["USD"] == pytest.approx(7.15)


def test_migration_upgrades_a_legacy_database(tmp_path):
    """老库（只有 001）升级：加列不丢数据，历史行的 cost 仍按原值保留。"""
    conn = sqlite3.connect(tmp_path / "legacy.db")
    conn.row_factory = sqlite3.Row
    try:
        legacy = (PLUGIN_DIR / "migrations" / "001_init.sql").read_text(encoding="utf-8")
        for statement in _split_sql(legacy):
            conn.execute(statement)
        # 老库的迁移账本里已经记着 001（否则升级会把建表语句再跑一遍）
        conn.execute(
            "CREATE TABLE _portico_migrations (plugin_id TEXT NOT NULL, version TEXT NOT NULL,"
            " applied_at TEXT NOT NULL, PRIMARY KEY (plugin_id, version))"
        )
        conn.execute(
            "INSERT INTO _portico_migrations (plugin_id, version, applied_at)"
            " VALUES ('meter.sqlite', '001_init', '2026-12-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, provider, model, usage_source,"
            " cost_usd, price_version) VALUES ('old', '2026-12-01T00:00:00+00:00',"
            " 'zhipu', 'glm-4.7', 'provider', 0.5, '2026-12-01')"
        )
        conn.commit()

        done = migrate(conn, "meter.sqlite", PLUGIN_DIR / "migrations")
        assert "002_cost_currency" in done
        assert "003_tiers_and_ttl" in done
        row = dict(conn.execute("SELECT * FROM usage_events").fetchone())
        assert row["cost_usd"] == pytest.approx(0.5)
        # 历史行没有币种：保持 NULL（当时口径），不猜也不改
        assert row["cost_currency"] is None
        # 历史行没拆 TTL：两列保持 NULL，成本仍按 cache_write_tokens 整笔算
        assert row["cache_write_5m_tokens"] is None
        assert row["cache_write_1h_tokens"] is None
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(usage_daily)")}
        assert {"cost_currency", "unpriced_requests"} <= columns
        # 对账快照表跟着建好，reprice 才有地方落
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "cost_snapshots" in tables
    finally:
        conn.close()

"""P1：分档价（tiers / peak）、缓存写 TTL 分档、对账（cost_snapshots）。

分档与对账的语义都写在 `docs/usage-cost-plan.md` §4/§7/§10：
- 选档只发生在 `price_for(provider, model, usage, ts)`，`compute_cost` 只拿选好的单价；
- 有档位的价目表必须写 `tier_version`，它拼进 `price_version`（历史账才复现得出来）；
- `usage_events` 只追加，重算结果写 `cost_snapshots`。
"""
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

from portico.kernel.harness import PluginHarness
from portico.kernel.plugins import PluginState
from portico.kernel.types import Usage, UsageRecord

# LiteLLM 导入时会联网拉价格表；测试里强制走本地映射
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
try:  # 预热分词器，免得后台线程在断言期间还在导入
    importlib.import_module("litellm")
except Exception:  # noqa: BLE001
    pass

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "meter_sqlite"
DB_NAME = "meter.db"
SHANGHAI = ZoneInfo("Asia/Shanghai")

# 一份自足的价目表：分档、分时、TTL 分档都覆盖到，不依赖内置表的具体数字。
PRICING = {
    "fake/tiered": {
        "input": 2.0,
        "output": 8.0,
        "cached_read": 0.4,
        "cached_write": 0.0,
        "tiers": [
            {"when": {"input_gte": 32768}, "input": 4.0, "output": 16.0, "cached_read": 0.8},
            {"when": {"output_gte": 200}, "input": 3.0, "output": 14.0},
        ],
    },
    "fake/peaky": {
        "input": 4.5,
        "output": 13.5,
        "cached_read": 0.15,
        "cached_write": 0.0,
        "peak": {
            "factor": 2.0,
            "timezone": "Asia/Shanghai",
            "windows": ["09:00-12:00", "14:00-18:00"],
            "weekdays": [1, 2, 3, 4, 5],
            "holidays": ["2026-12-25"],
        },
    },
    "fake/ttl": {
        "input": 20.0,
        "output": 100.0,
        "cached_read": 2.0,
        "cached_write": 20.0,
        "cached_write_5m": 20.0,
        "cached_write_1h": 40.0,
    },
}


def _plugin_module() -> Any:
    if str(PLUGIN_DIR) not in sys.path:
        sys.path.insert(0, str(PLUGIN_DIR))
    return importlib.import_module("portico_meter_sqlite")


def _meter(harness: PluginHarness) -> Any:
    meter = harness.kernel.capabilities.get_from("meter.sqlite", "meter")
    assert meter is not None
    return meter


def _rows(harness: PluginHarness, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    conn = sqlite3.connect(harness.kernel.storage.sqlite_path(DB_NAME))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


@pytest.fixture
async def make_meter(make_harness):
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


# ---------- 长度档 ----------


def test_tier_matches_by_input_length() -> None:
    """输入 ≥32K 命中窄档；下面那条按书写顺序排在后面，不参与。"""
    module = _plugin_module()
    price = module.Price.from_mapping(PRICING["fake/tiered"])
    short = price.resolve(Usage(input_tokens=1000, output_tokens=10))
    assert (short.input, short.output, short.cached_read) == (2.0, 8.0, 0.4)
    long = price.resolve(Usage(input_tokens=32_768, output_tokens=10))
    assert (long.input, long.output, long.cached_read) == (4.0, 16.0, 0.8)
    # 选完档的单价不再带档位规则，避免重复选档
    assert long.tiers == () and long.peak is None


def test_tier_falls_through_in_written_order() -> None:
    """只写 output 的档只覆盖 output，其余字段沿用基础档。"""
    module = _plugin_module()
    price = module.Price.from_mapping(PRICING["fake/tiered"])
    realtime = price.resolve(Usage(input_tokens=1000, output_tokens=200))
    assert (realtime.input, realtime.output) == (3.0, 14.0)
    assert realtime.cached_read == pytest.approx(0.4)


def test_long_input_beats_long_output_when_both_match() -> None:
    """两个档都命中时取先写的那条（更窄的档写在前面）。"""
    module = _plugin_module()
    price = module.Price.from_mapping(PRICING["fake/tiered"])
    both = price.resolve(Usage(input_tokens=40_000, output_tokens=500))
    assert (both.input, both.output) == (4.0, 16.0)


def test_resolve_without_usage_keeps_base_tier() -> None:
    """不知道用量时给基础档（只问「这个型号多少钱」的场景）。"""
    module = _plugin_module()
    price = module.Price.from_mapping(PRICING["fake/tiered"])
    base = price.resolve()
    assert (base.input, base.output) == (2.0, 8.0)


# ---------- 分时档 ----------


def test_peak_doubles_inside_the_window() -> None:
    """北京时间工作日 10:00 在高峰里：整行单价 ×2（2026-12-24 是周四）。"""
    module = _plugin_module()
    price = module.Price.from_mapping(PRICING["fake/peaky"])
    moment = datetime(2026, 12, 24, 10, 0, tzinfo=SHANGHAI)
    peak = price.resolve(Usage(input_tokens=1000), moment)
    assert (peak.input, peak.output, peak.cached_read) == (9.0, 27.0, 0.3)


@pytest.mark.parametrize(
    ("moment", "why"),
    [
        (datetime(2026, 12, 24, 13, 0, tzinfo=SHANGHAI), "午休不在时段里"),
        (datetime(2026, 12, 24, 12, 0, tzinfo=SHANGHAI), "区间是半开的：12:00 已结束"),
        (datetime(2026, 12, 24, 8, 59, tzinfo=SHANGHAI), "还没到 9:00"),
        (datetime(2026, 12, 26, 10, 0, tzinfo=SHANGHAI), "周六不是工作日"),
        (datetime(2026, 12, 25, 10, 0, tzinfo=SHANGHAI), "节假日全天按闲时算"),
    ],
)
def test_peak_is_idle_outside_window(moment: datetime, why: str) -> None:
    module = _plugin_module()
    price = module.Price.from_mapping(PRICING["fake/peaky"])
    idle = price.resolve(Usage(input_tokens=1000), moment)
    assert (idle.input, idle.output) == (4.5, 13.5), why


def test_peak_uses_the_rule_timezone_not_utc() -> None:
    """UTC 02:00 = 北京时间 10:00：按规则时区判，而不是按 ts 自带的 UTC。"""
    module = _plugin_module()
    price = module.Price.from_mapping(PRICING["fake/peaky"])
    moment = datetime(2026, 12, 24, 2, 0, tzinfo=UTC)
    assert price.resolve(Usage(input_tokens=10), moment).input == 9.0


def test_peak_multiplies_the_selected_tier() -> None:
    """先选长度档，再乘时段倍率：两条规则叠加。"""
    module = _plugin_module()
    price = module.Price.from_mapping(
        {
            "input": 1.0,
            "output": 2.0,
            "tiers": [{"when": {"input_gte": 10}, "input": 5.0}],
            "peak": {"factor": 3.0, "timezone": "Asia/Shanghai", "windows": ["00:00-24:00"]},
        }
    )
    moment = datetime(2026, 12, 24, 10, 0, tzinfo=SHANGHAI)
    resolved = price.resolve(Usage(input_tokens=20), moment)
    assert resolved.input == pytest.approx(15.0)
    assert resolved.output == pytest.approx(6.0)


def test_peak_without_windows_is_ignored() -> None:
    """`peak:` 只写了 factor 而没写时段 → 不参与计算（别把全天都乘上）。"""
    module = _plugin_module()
    assert module.PeakRule.from_mapping({"factor": 2.0}) is None
    assert module.PeakRule.from_mapping({"windows": ["09:00-12:00"]}) is None


# ---------- 缓存写入 TTL 分档 ----------


def _usage(**kwargs: int) -> Usage:
    return Usage(**kwargs)


def test_compute_cost_splits_cache_write_by_ttl() -> None:
    """5min 与 1h 各按自己的价，余量仍走 cached_write。"""
    module = _plugin_module()
    price = module.Price.from_mapping(PRICING["fake/ttl"])
    usage = _usage(
        cache_write_tokens=1000,
        cache_write_5m_tokens=600,
        cache_write_1h_tokens=300,
    )
    # 600×20 + 300×40 + 余 100×20（5min 与 1h 之和没超过总数，余量走 cached_write）
    assert module.compute_cost(usage, price) == pytest.approx((600 * 20 + 300 * 40 + 100 * 20) / 1e6)


def test_compute_cost_without_ttl_split_is_unchanged() -> None:
    """厂商不分档（两列为 0）时整笔按 cached_write，口径与 P0 一致。"""
    module = _plugin_module()
    price = module.Price.from_mapping(PRICING["fake/ttl"])
    usage = _usage(cache_write_tokens=1000)
    assert module.compute_cost(usage, price) == pytest.approx(1000 * 20 / 1e6)


def test_compute_cost_clamps_ttl_parts_to_total() -> None:
    """厂商数据不一致（两档之和超过总数）时不重复计费，多出来的按 cached_write。"""
    module = _plugin_module()
    price = module.Price.from_mapping(PRICING["fake/ttl"])
    usage = _usage(
        cache_write_tokens=100,
        cache_write_5m_tokens=80,
        cache_write_1h_tokens=80,
    )
    # 5min 取 80，1h 只剩 20，余量 0
    assert module.compute_cost(usage, price) == pytest.approx((80 * 20 + 20 * 40) / 1e6)


async def test_ttl_columns_are_persisted(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        await _meter(h).record(
            UsageRecord(
                request_id="r_ttl",
                provider="fake",
                model="ttl",
                usage=Usage(
                    cache_write_tokens=1000,
                    cache_write_5m_tokens=600,
                    cache_write_1h_tokens=400,
                ),
            )
        )
        row = _rows(h, "SELECT * FROM usage_events")[0]
        assert row["cache_write_5m_tokens"] == 600
        assert row["cache_write_1h_tokens"] == 400
        assert row["cost_usd"] == pytest.approx((600 * 20 + 400 * 40) / 1e6)


# ---------- 版本号 ----------


async def test_price_version_folds_in_tier_version(make_meter):
    """带档位的价目表：price_version = 表版本 + `+tier.<规则版本>`。

    插件配置只给了 pricing，表版本与规则版本仍来自内置价目表 —— 这正是「改价改
    表版本」的落点：不写 price_version 时口径永远跟着价目表走。
    """
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        version = _meter(h).price_version
        assert "+tier." in version, version
        await _meter(h).record(
            UsageRecord(
                request_id="r_ver",
                provider="fake",
                model="tiered",
                usage=Usage(input_tokens=1000, output_tokens=10),
            )
        )
        assert _rows(h, "SELECT price_version FROM usage_events")[0]["price_version"] == version


def test_combined_version_shapes() -> None:
    module = _plugin_module()
    assert module.PricingBook(version="2026-12-24").combined_version() == "2026-12-24"
    assert module.PricingBook(version="2026-12-24", tier_version="3").combined_version() == (
        "2026-12-24+tier.3"
    )
    assert module.PricingBook(tier_version="3").combined_version() == "tier.3"


async def test_explicit_price_version_wins_over_book(make_meter):
    """配置里显式写 price_version 时用它（运维自己维护表版本的场景）。"""
    async with make_meter(db_name=DB_NAME, pricing=PRICING, price_version="my-2026-12") as h:
        assert _meter(h).price_version == "my-2026-12"


# ---------- 对账（cost_snapshots） ----------


async def test_reprice_appends_snapshots_and_leaves_events_untouched(make_meter):
    """重算只追加 cost_snapshots：usage_events 的 cost 一个字节都不改。"""
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        await meter.record(
            UsageRecord(
                request_id="r_old",
                provider="fake",
                model="tiered",
                usage=Usage(input_tokens=1000, output_tokens=10),
            )
        )
        before = _rows(h, "SELECT * FROM usage_events")[0]

        report = await meter.reprice()
        assert report["scanned"] == 1
        assert report["written"] == 1
        assert report["changed"] == 0  # 同一份价目表：金额没变
        assert report["cost_before"] == pytest.approx(before["cost_usd"])
        assert report["cost_after"] == pytest.approx(before["cost_usd"])

        after = _rows(h, "SELECT * FROM usage_events")[0]
        assert after == before  # 只读不写
        snapshots = _rows(h, "SELECT * FROM cost_snapshots")
        assert len(snapshots) == 1
        assert snapshots[0]["request_id"] == "r_old"
        assert snapshots[0]["price_version"] == meter.price_version
        assert snapshots[0]["cost_usd"] == pytest.approx(before["cost_usd"])
        assert snapshots[0]["cost_currency"] == "CNY"


async def test_reprice_is_idempotent_per_version(make_meter):
    """同一价目表版本重复跑不灌重复快照；force 才覆盖。"""
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        await meter.record(
            UsageRecord(
                request_id="r_once",
                provider="fake",
                model="tiered",
                usage=Usage(input_tokens=1000, output_tokens=10),
            )
        )
        assert (await meter.reprice())["written"] == 1
        assert (await meter.reprice())["scanned"] == 0  # 已经算过，跳过
        assert len(await meter.snapshots()) == 1
        forced = await meter.reprice(force=True)
        assert forced["written"] == 1
        assert len(await meter.snapshots()) == 1  # 同版本仍是那一份，不是追加两份


async def test_reprice_dry_run_writes_nothing(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        await meter.record(
            UsageRecord(
                request_id="r_dry",
                provider="fake",
                model="tiered",
                usage=Usage(input_tokens=1000, output_tokens=10),
            )
        )
        report = await meter.reprice(dry_run=True)
        assert report["scanned"] == 1
        assert report["written"] == 0
        assert report["snapshots"][0]["cost_usd"] == pytest.approx(report["cost_after"])
        assert await meter.snapshots() == []


async def test_reprice_uses_tiers_when_recomputing(make_meter):
    """历史行没按档算（P0 的行）：重算按现在的档位算出更高的钱，差额与分组都报出来。"""
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        # 模拟 P0 落下的账：长输入但按基础档算
        conn = sqlite3.connect(h.kernel.storage.sqlite_path(DB_NAME))
        try:
            with conn:
                conn.execute(
                    "INSERT INTO usage_events (request_id, ts, provider, model, input_tokens,"
                    " output_tokens, reasoning_tokens, cached_tokens, cache_write_tokens,"
                    " usage_source, cost_usd, cost_currency, price_version)"
                    " VALUES ('r_p0', '2026-12-24T02:00:00.000000+00:00', 'fake', 'tiered',"
                    " 40000, 10, 0, 0, 0, 'provider', 0.08008, 'CNY', '2026-12-23')"
                )
        finally:
            conn.close()

        report = await meter.reprice()
        assert report["scanned"] == 1
        assert report["changed"] == 1
        # 40000×4 + 10×16 = 160160 / 1e6
        assert report["cost_after"] == pytest.approx(0.16016)
        assert report["delta"] == pytest.approx(0.16016 - 0.08008)
        assert report["groups"]["2026-12-23"]["requests"] == 1
        snapshot = (await meter.snapshots())[0]
        assert snapshot["cost_usd"] == pytest.approx(0.16016)


async def test_reprice_applies_peak_at_the_record_time(make_meter):
    """重算用记录自己的 ts 判分时档，不是「现在」。"""
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        conn = sqlite3.connect(h.kernel.storage.sqlite_path(DB_NAME))
        try:
            with conn:
                for request_id, ts in (
                    ("r_peak", "2026-12-24T02:00:00.000000+00:00"),  # 北京 10:00
                    ("r_idle", "2026-12-24T14:00:00.000000+00:00"),  # 北京 22:00
                ):
                    conn.execute(
                        "INSERT INTO usage_events (request_id, ts, provider, model, input_tokens,"
                        " output_tokens, reasoning_tokens, cached_tokens, cache_write_tokens,"
                        " usage_source, price_version)"
                        f" VALUES ('{request_id}', '{ts}', 'fake', 'peaky', 1000, 0, 0, 0, 0,"
                        " 'provider', '2026-12-23')"
                    )
        finally:
            conn.close()

        report = await meter.reprice()
        by_id = {item["request_id"]: item["cost_usd"] for item in report["snapshots"]}
        assert by_id["r_peak"] == pytest.approx(1000 * 9.0 / 1e6)
        assert by_id["r_idle"] == pytest.approx(1000 * 4.5 / 1e6)


async def test_reprice_skips_unpriced_rows(make_meter):
    """当前价目表里没这个型号：只计数、不落快照（不能写 0，也不能挡住以后补价）。"""
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        await meter.record(
            UsageRecord(
                request_id="r_gone",
                provider="fake",
                model="removed-model",
                usage=Usage(input_tokens=10, output_tokens=2),
            )
        )
        report = await meter.reprice()
        assert report["scanned"] == 1
        assert report["unpriced_requests"] == 1
        assert report["written"] == 0
        assert await meter.snapshots() == []
        # 没落快照 → 下次（补了价之后）还会重新尝试这一条
        assert (await meter.reprice())["scanned"] == 1


async def test_reprice_respects_since_until_and_limit(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        conn = sqlite3.connect(h.kernel.storage.sqlite_path(DB_NAME))
        try:
            with conn:
                for index, ts in enumerate(
                    ("2026-12-01T00:00:00.000000+00:00", "2026-12-10T00:00:00.000000+00:00",
                     "2026-12-20T00:00:00.000000+00:00")
                ):
                    conn.execute(
                        "INSERT INTO usage_events (request_id, ts, provider, model, input_tokens,"
                        " output_tokens, reasoning_tokens, cached_tokens, cache_write_tokens,"
                        " usage_source, price_version)"
                        f" VALUES ('r_{index}', '{ts}', 'fake', 'tiered', 1000, 10, 0, 0, 0,"
                        " 'provider', '2026-12-23')"
                    )
        finally:
            conn.close()

        window = await meter.reprice(since="2026-12-05", until="2026-12-15")
        assert window["scanned"] == 1
        assert (await meter.snapshots())[0]["request_id"] == "r_1"

        limited = await meter.reprice(limit=1)
        assert limited["scanned"] == 1


def test_book_reports_whether_tier_rules_need_a_version() -> None:
    """带档位规则的价目表要能自报「该有 tier_version 了」（setup 据此告警）。"""
    module = _plugin_module()
    plain = module.PricingBook(
        models={"fake/plain": module.Price.from_mapping({"input": 1.0})}
    )
    assert plain.has_tier_rules() is False
    tiered = module.PricingBook(
        models={"fake/tiered": module.Price.from_mapping(PRICING["fake/tiered"])}
    )
    assert tiered.has_tier_rules() is True


# ---------- 价目表导出（给设置页用的视图） ----------


async def test_pricing_snapshot_reports_layers_and_unpriced(make_meter):
    """导出要能回答三件事：生效价是多少、每个字段来自哪一层、哪些部署没配价。"""
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        body = meter.pricing_snapshot(models=["fake/tiered", "fake/missing"])
        assert body["price_version"] == meter.price_version
        assert body["currency"] == "CNY"
        assert body["has_tier_rules"] is True
        assert body["unpriced"] == ["fake/missing"]

        row = next(item for item in body["rows"] if item["key"] == "fake/tiered")
        assert row["rates"]["input"] == 2.0
        assert row["tiers"][0]["when"] == {"input_gte": 32768}
        # 这份价来自插件配置，每一层都标 plugin（内置表里没有 fake/*）
        assert set(row["origins"].values()) == {"plugin"}


def test_pricing_snapshot_marks_builtin_rows(make_meter):
    """内置表的行也要出现在导出里（界面要看全表），来源标 builtin。"""
    module = _plugin_module()
    book = module.load_pricing({}, None)
    builtin_key = sorted(book.models)[0]
    body = module.SqliteMeter.__new__(module.SqliteMeter)  # 只为拿方法，不建库
    body._book = book
    body._pricing = book.models
    body._currency = book.currency
    body._price_version = book.combined_version()
    snapshot = module.SqliteMeter.pricing_snapshot(body)
    row = next(item for item in snapshot["rows"] if item["key"] == builtin_key)
    assert set(row["origins"].values()) == {"builtin"}


# ---------- 对账并排视图 ----------


async def test_reconciliation_pairs_snapshot_with_original_row(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        conn = sqlite3.connect(h.kernel.storage.sqlite_path(DB_NAME))
        try:
            with conn:
                conn.execute(
                    "INSERT INTO usage_events (request_id, ts, provider, model, input_tokens,"
                    " output_tokens, reasoning_tokens, cached_tokens, cache_write_tokens,"
                    " usage_source, cost_usd, cost_currency, price_version)"
                    " VALUES ('r_pair', '2026-12-24T02:00:00.000000+00:00', 'fake', 'tiered',"
                    " 1000, 10, 0, 0, 0, 'provider', 0.00208, 'CNY', '2026-12-23')"
                )
        finally:
            conn.close()

        await meter.reprice()
        rows = await meter.reconciliation()
        assert len(rows) == 1
        item = rows[0]
        assert item["request_id"] == "r_pair"
        assert item["provider"] == "fake" and item["model"] == "tiered"
        assert item["cost_before"] == pytest.approx(0.00208)
        assert item["price_version_before"] == "2026-12-23"
        assert item["price_version"] == meter.price_version
        assert item["cost_usd"] == pytest.approx(0.00208)
        assert item["delta"] == pytest.approx(0.0)


async def test_reconciliation_filters_by_version_and_request(make_meter):
    async with make_meter(db_name=DB_NAME, pricing=PRICING) as h:
        meter = _meter(h)
        for request_id in ("r_a", "r_b"):
            await meter.record(
                UsageRecord(
                    request_id=request_id,
                    provider="fake",
                    model="tiered",
                    usage=Usage(input_tokens=1000, output_tokens=10),
                )
            )
        await meter.reprice()

        assert len(await meter.reconciliation()) == 2
        assert len(await meter.reconciliation(request_id="r_a")) == 1
        assert len(await meter.reconciliation(price_version="nope")) == 0
        assert len(await meter.reconciliation(limit=1)) == 1

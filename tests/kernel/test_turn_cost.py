"""单轮预算用的费用估算（`ChatPipeline._turn_cost`）。

口径必须与 `meter_sqlite.compute_cost` 数值一致：同一个用量在 meter 写的账里与在
预算判断里算出来的钱不同，就会出现「账上没超、预算先停」或者反过来。这里盯三件事：
选档要传用量与时间、TTL 分档要拆开算、第三方 meter 的 2 参 `price_for` 不能炸。
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from portico.kernel.pipeline import _Turn
from portico.kernel.types import Usage


class _Price:
    """最小单价对象：字段名与 meter 的 `Price` 一致。"""

    def __init__(self, **rates: float) -> None:
        self.input = rates.get("input", 0.0)
        self.output = rates.get("output", 0.0)
        self.cached_read = rates.get("cached_read", 0.0)
        self.cached_write = rates.get("cached_write", 0.0)
        self.cached_write_5m = rates.get("cached_write_5m", 0.0)
        self.cached_write_1h = rates.get("cached_write_1h", 0.0)


class _Meter:
    """记录调用参数的假 meter。"""

    currency = "CNY"

    def __init__(self, price: _Price | None) -> None:
        self.price = price
        self.calls: list[tuple[Any, ...]] = []

    def price_for(self, provider: str, model: str, usage: Usage, ts: datetime) -> _Price | None:
        self.calls.append((provider, model, usage, ts))
        return self.price


class _LegacyMeter:
    """只实现 `price_for(provider, model)` 的第三方 meter（旧接口）。"""

    currency = "CNY"

    def __init__(self, price: _Price | None) -> None:
        self.price = price
        self.calls: list[tuple[Any, ...]] = []

    def price_for(self, provider: str, model: str) -> _Price | None:
        self.calls.append((provider, model))
        return self.price


class _Deployment:
    provider = "fake"
    model = "tiered"


def _turn(usage: Usage) -> _Turn:
    turn = _Turn()
    turn.usage = usage
    return turn


def _cost(harness: Any, meter: Any, usage: Usage) -> tuple[float | None, str]:
    harness.provide("meter", meter, plugin_id="test.meter", priority=9000)
    pipeline = harness.kernel.pipeline
    return pipeline._turn_cost(_turn(usage), _Deployment())  # type: ignore[arg-type]


async def test_turn_cost_passes_usage_and_time_to_price_for(harness):
    """选档要这次调用的用量与时间，否则分档价在预算侧永远按基础档算。"""
    meter = _Meter(_Price(input=2.0, output=8.0))
    before = datetime.now(UTC)
    cost, currency = _cost(harness, meter, Usage(input_tokens=1000, output_tokens=10))
    assert currency == "CNY"
    assert cost == pytest.approx((1000 * 2.0 + 10 * 8.0) / 1e6)
    args = meter.calls[0]
    assert args[0] == "fake" and args[1] == "tiered"
    assert isinstance(args[2], Usage)
    assert isinstance(args[3], datetime) and args[3].tzinfo is not None
    assert args[3] >= before


async def test_turn_cost_splits_cache_write_by_ttl(harness):
    """TTL 两档各按自己的价：与 meter 的账必须算出同一个数。"""
    meter = _Meter(
        _Price(input=20.0, output=100.0, cached_read=2.0, cached_write=20.0,
               cached_write_5m=20.0, cached_write_1h=40.0)
    )
    usage = Usage(
        input_tokens=1000,
        output_tokens=10,
        cache_write_tokens=1000,
        cache_write_5m_tokens=600,
        cache_write_1h_tokens=300,
    )
    cost, _ = _cost(harness, meter, usage)
    expected = (1000 * 20.0 + 10 * 100.0 + 600 * 20.0 + 300 * 40.0 + 100 * 20.0) / 1e6
    assert cost == pytest.approx(expected)


async def test_turn_cost_without_ttl_rates_uses_single_bucket(harness):
    """不分档的厂商：整笔按 cached_write，口径与 P0 一致。"""
    meter = _Meter(_Price(input=20.0, output=100.0, cached_read=2.0, cached_write=20.0))
    usage = Usage(input_tokens=1000, output_tokens=10, cache_write_tokens=1000)
    cost, _ = _cost(harness, meter, usage)
    assert cost == pytest.approx((1000 * 20.0 + 10 * 100.0 + 1000 * 20.0) / 1e6)


async def test_turn_cost_accepts_legacy_two_arg_price_for(harness):
    """第三方 meter 只实现了 `price_for(provider, model)`：退回两参调用，不报错。"""
    meter = _LegacyMeter(_Price(input=1.0, output=2.0))
    cost, _ = _cost(harness, meter, Usage(input_tokens=1000, output_tokens=10))
    assert cost == pytest.approx((1000 * 1.0 + 10 * 2.0) / 1e6)


async def test_turn_cost_is_none_when_unpriced(harness):
    """没配价就给 None（预算按 token 停），不是 0。"""
    meter = _Meter(None)
    cost, currency = _cost(harness, meter, Usage(input_tokens=10, output_tokens=2))
    assert cost is None
    assert currency == "CNY"


async def test_turn_cost_prefers_the_recorded_cost(harness):
    """适配器已经给了 cost（带币种）时直接用，不再自己算。"""
    meter = _Meter(_Price(input=99.0))
    harness.provide("meter", meter, plugin_id="test.meter", priority=9000)
    usage = Usage(input_tokens=10, cost_usd=0.42, cost_currency="USD")
    cost, currency = harness.kernel.pipeline._turn_cost(_turn(usage), _Deployment())
    assert (cost, currency) == (0.42, "USD")
    assert meter.calls == []

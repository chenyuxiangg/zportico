"""meter.sqlite：Token 统计、成本计算与日汇总。

明细表 `usage_events` 只追加不更新；日汇总 `usage_daily` 在每次写入后增量维护，
报表与用量页直接读它。成本按合并后的价目表（内置 `kernel/pricing_book.yaml` <
`budgets.yaml` 的 `pricing:` < 插件配置 `pricing:`，每 1M tokens）计算，币种见
`currency`（缺省跟价目表，当前是 CNY），每条记录都带 `cost_currency`。
价格缺失时成本留空（NULL，界面显示「—」，不是 0），但价格版本照记，避免改价后
历史账单失真。

分档价（P1）：价目表的单行可以带 `tiers:`（按输入/输出长度选档）与 `peak:`
（按时段乘倍），由 `price_for(provider, model, usage, ts)` 选好档再算钱；
`compute_cost` 拿到的已经是选好档的价格。带分档规则的价目表必须写 `tier_version`，
它会拼进 `price_version`（`2026-12-24+tier.1`），否则历史账无法复现。

缓存写入按 TTL 拆两档（Kimi / Anthropic）：`cache_write_5m_tokens` 与
`cache_write_1h_tokens` 分别按 `cached_write_5m` / `cached_write_1h` 计价，
没拆的余量仍按 `cached_write` 算。

厂商没回 usage 时按 §07 兜底：优先用 LiteLLM 的分词器，不可用则按
"CJK 逐字 1 token、ASCII 每 4 字符 1 token" 粗估，并把来源标记为 `estimated`。

对账：`reprice()` 按当前价目表重算一段时间的明细，结果**追加**进 `cost_snapshots`
（只追加不 UPDATE），两份账并排看。
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import sqlite3
import threading
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field

from portico.kernel.pricing import RATE_KEYS
from portico.kernel.storage import migrate
from portico.sdk import (
    CanonicalRequest,
    CanonicalResponse,
    PluginBase,
    Usage,
    UsageRecord,
    hook,
)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"

#: p95 近似用的样本窗口：每个分组只保留最近的 N 个时延样本
LATENCY_WINDOW = 512
#: 估算时最多等 LiteLLM 分词器的秒数（导入要十几秒，不能占住请求路径）
ESTIMATE_WAIT_S = 1.0
#: request.started 上下文缓存的上限（正常流程都会在 on_llm_post 里取走）
PENDING_LIMIT = 2048
#: 内存里保留的日汇总分组数上限
GROUP_CACHE_LIMIT = 4096

#: summary 的分组维度 -> SQL 表达式
GROUP_EXPRESSIONS: dict[str, str] = {
    "model": "model",
    "alias": "alias",
    "client": "client",
    "task": "task_id",
    "day": "substr(ts, 1, 10)",
}

#: query / summary 支持的等值过滤列
FILTER_COLUMNS = (
    "alias",
    "provider",
    "model",
    "client",
    "task_id",
    "status",
    "conversation_id",
    "trace_id",
)

_RELATIVE_RE = re.compile(r"^(\d+)\s*([smhdw])$")
_RELATIVE_UNITS = {
    "s": timedelta(seconds=1),
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}


class Config(BaseModel):
    """插件配置：多余键直接报错（extra=forbid）。"""

    model_config = ConfigDict(extra="forbid")

    #: 价格表：键是 `provider/model`，值是「每 1M token」的单价，币种见 currency。
    #: 它覆盖内置价目表（`src/portico/kernel/pricing_book.yaml`）与 budgets.yaml，按字段合并。
    pricing: dict[str, dict[str, Any]] = Field(default_factory=dict)
    #: 价格与账单的币种（USD / CNY）。表里的数字按这个币种解释，界面按它显示符号。
    #: 留空则用内置价目表声明的币种（当前是 CNY）。
    currency: Literal["USD", "CNY"] | None = None
    #: 价格版本：报表里记录它，改价后历史账单不失真。留空则用内置价目表的 version。
    price_version: str = ""
    #: 换一份价目表（内网/离线部署）：留空用随代码发布的 `kernel/pricing_book.yaml`。
    pricing_book: str | None = None
    #: 落库文件名；缺省用内核的默认库
    db_name: str | None = None
    #: 厂商没回 usage 时是否本地估算
    estimate: bool = True


#: 分时档的兜底时区：容器里常没有 tzdata，取不到 IANA 时区就按固定 +08:00 判高峰。
_PEAK_FALLBACK_OFFSET = timezone(timedelta(hours=8))
#: 单价字段（基础档与长度档共用）：分时档乘倍、分档覆盖都只动这些字段。
#: 与写侧校验共用一份定义（`kernel/pricing.py`），避免字段名漂移。
_RATE_KEYS = RATE_KEYS


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@lru_cache(maxsize=8)
def _load_zone(name: str) -> tzinfo:
    """取 IANA 时区；系统没有 tzdata 时退回固定 +08:00（中国不实行夏令时）。"""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return _PEAK_FALLBACK_OFFSET


def _parse_clock(text: str) -> int | None:
    """`"09:00"` → 540（当天第几分钟）；格式不对返回 None。"""
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", text.strip())
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 24 and 0 <= minute < 60):
        return None
    return hour * 60 + minute


@dataclass(frozen=True)
class PeakRule:
    """分时档：落在高峰时段内就把单价乘 `factor`。

    时段按 `timezone` 的本地时间判，`windows` 是半开区间 `[起, 止)`；`weekdays`
    用 ISO 编号（周一 1 … 周日 7）；`holidays` 是本地日期（`YYYY-MM-DD`），
    节假日全天按闲时算。厂商的节假日表每年变，写在价目表里，改表就改规则版本。
    """

    factor: float = 1.0
    timezone: str = "Asia/Shanghai"
    windows: tuple[tuple[int, int], ...] = ()
    weekdays: frozenset[int] = frozenset({1, 2, 3, 4, 5})
    holidays: frozenset[str] = frozenset()

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> PeakRule | None:
        """解析 `peak:` 段；`factor <= 1` 或没有可用时段时返回 None（不参与计算）。"""
        factor = _as_float(data.get("factor"), 1.0)
        windows: list[tuple[int, int]] = []
        for entry in data.get("windows") or ():
            start_text, _, end_text = str(entry).partition("-")
            start, end = _parse_clock(start_text), _parse_clock(end_text)
            if start is not None and end is not None and start < end:
                windows.append((start, end))
        if factor <= 1.0 or not windows:
            return None
        weekdays = frozenset(
            day
            for day in (_as_int(value) for value in data.get("weekdays") or (1, 2, 3, 4, 5))
            if day is not None
        )
        holidays = frozenset(
            str(day).strip() for day in data.get("holidays") or () if str(day).strip()
        )
        return cls(
            factor=factor,
            timezone=str(data.get("timezone") or "Asia/Shanghai"),
            windows=tuple(windows),
            weekdays=weekdays,
            holidays=holidays,
        )

    def to_mapping(self) -> dict[str, Any]:
        """导出成 `peak:` 段的形状（界面与写回 budgets.yaml 用）。"""
        return {
            "factor": self.factor,
            "timezone": self.timezone,
            "windows": [
                f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}"
                for start, end in self.windows
            ],
            "weekdays": sorted(self.weekdays),
            "holidays": sorted(self.holidays),
        }

    def active(self, moment: datetime) -> bool:
        """这个时刻是否落在高峰时段（本地时区、工作日、非节假日）。"""
        local = moment.astimezone(_load_zone(self.timezone))
        if local.date().isoformat() in self.holidays:
            return False
        if self.weekdays and local.isoweekday() not in self.weekdays:
            return False
        minutes = local.hour * 60 + local.minute
        return any(start <= minutes < end for start, end in self.windows)


@dataclass(frozen=True)
class Tier:
    """长度档：按这次调用的 input/output token 数选档，命中就用本条的单价。

    条件是半开区间（`input_lt` 不含、`input_gte` 含），缺省字段表示不限。同一行
    多条 `tiers` 按书写顺序取第一条命中的，所以更窄的档写在前面。`rates` 只覆盖
    写出来的字段，没写的沿用基础档。
    """

    input_lt: int | None = None
    input_gte: int | None = None
    output_lt: int | None = None
    output_gte: int | None = None
    rates: dict[str, float] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> Tier | None:
        """解析一条 `tiers:` 条目；条件写在 `when:` 里，也接受平铺写法。"""
        when = data.get("when")
        when = when if isinstance(when, dict) else data
        rates = {key: _as_float(data[key]) for key in _RATE_KEYS if key in data}
        if not rates:
            return None
        return cls(
            input_lt=_as_int(when.get("input_lt")),
            input_gte=_as_int(when.get("input_gte")),
            output_lt=_as_int(when.get("output_lt")),
            output_gte=_as_int(when.get("output_gte")),
            rates=rates,
        )

    def to_mapping(self) -> dict[str, Any]:
        """导出成 `tiers:` 条目的形状（界面与写回 budgets.yaml 用）。"""
        when: dict[str, int] = {}
        for key in ("input_lt", "input_gte", "output_lt", "output_gte"):
            value = getattr(self, key)
            if value is not None:
                when[key] = value
        mapping: dict[str, Any] = {}
        if when:
            mapping["when"] = when
        mapping.update(self.rates)
        return mapping

    def matches(self, usage: Usage) -> bool:
        """这条档位是否覆盖本次用量（输出侧把推理 token 算进去，与计费口径一致）。"""
        input_tokens = usage.input_tokens
        output_tokens = usage.output_tokens + usage.reasoning_tokens
        if self.input_lt is not None and input_tokens >= self.input_lt:
            return False
        if self.input_gte is not None and input_tokens < self.input_gte:
            return False
        if self.output_lt is not None and output_tokens >= self.output_lt:
            return False
        if self.output_gte is not None and output_tokens < self.output_gte:
            return False
        return True


@dataclass(frozen=True)
class Price:
    """某个 `provider/model` 的价格（每 1M tokens，币种见价目表 / 配置的 currency）。

    基础字段是「没选档时」的单价；`tiers` 按长度选档、`peak` 按时段乘倍，都由
    `resolve()` 落到具体一次调用上，`compute_cost` 只拿选好档的 `Price`。
    """

    input: float = 0.0
    output: float = 0.0
    cached_read: float = 0.0
    cached_write: float = 0.0
    #: 缓存写入按 TTL 分档时的单价（每 1M tokens）。都为 0 表示不分档：整笔按 cached_write。
    cached_write_5m: float = 0.0
    cached_write_1h: float = 0.0
    #: 价格出处（厂商定价页 / 「按某型号同价」等），只给人排查用，不参与计算。
    source: str = ""
    #: 长度档：按书写顺序取第一条命中的；都不命中就用基础字段。
    tiers: tuple[Tier, ...] = ()
    #: 分时档：命中高峰时段时整行单价乘 factor。
    peak: PeakRule | None = None

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> Price:
        tiers = tuple(
            tier
            for tier in (
                Tier.from_mapping(item)
                for item in data.get("tiers") or ()
                if isinstance(item, dict)
            )
            if tier is not None
        )
        peak_data = data.get("peak")
        return cls(
            input=_as_float(data.get("input")),
            output=_as_float(data.get("output")),
            cached_read=_as_float(data.get("cached_read")),
            cached_write=_as_float(data.get("cached_write")),
            cached_write_5m=_as_float(data.get("cached_write_5m")),
            cached_write_1h=_as_float(data.get("cached_write_1h")),
            source=str(data.get("source") or ""),
            tiers=tiers,
            peak=PeakRule.from_mapping(peak_data) if isinstance(peak_data, dict) else None,
        )

    def to_mapping(self) -> dict[str, Any]:
        """导出成一行价目表的形状（`tiers:` / `peak:` 也一并展开，界面与写回用）。

        只写非零字段：写回 `budgets.yaml` 时是一份「只覆盖这些字段」的差量，
        省略的字段继续沿用下层（内置表 / 插件配置），语义与 `load_pricing` 一致。
        """
        mapping: dict[str, Any] = {}
        for key in _RATE_KEYS:
            value = getattr(self, key)
            if value:
                mapping[key] = value
        if self.source:
            mapping["source"] = self.source
        if self.tiers:
            mapping["tiers"] = [tier.to_mapping() for tier in self.tiers]
        if self.peak is not None:
            mapping["peak"] = self.peak.to_mapping()
        return mapping

    def resolve(self, usage: Usage | None = None, ts: datetime | None = None) -> Price:
        """选出这次调用该用的单价：先按长度选档，再按时段乘倍。

        `usage` 缺省（只查到型号、不知道用了多少）时用基础档；`ts` 缺省按当前
        时间判时段。返回值里 `tiers` / `peak` 已清空，避免重复选档。
        """
        rates: dict[str, float] = {}
        if usage is not None:
            for tier in self.tiers:
                if tier.matches(usage):
                    rates = dict(tier.rates)
                    break
        if self.peak is not None:
            moment = ts or datetime.now(UTC)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
            if self.peak.active(moment):
                base = {key: getattr(self, key) for key in _RATE_KEYS}
                base.update(rates)
                rates = {key: value * self.peak.factor for key, value in base.items()}
        if not rates:
            return replace(self, tiers=(), peak=None)
        return replace(self, tiers=(), peak=None, **rates)


@dataclass
class _GroupAgg:
    """单个日汇总分组的增量状态。

    `ttft_sum/ttft_count` 维护平均 TTFT（精确，覆盖分组内全部样本）；
    `latencies` 只留最近 `LATENCY_WINDOW` 个时延样本，p95 由它近似。
    """

    ttft_sum: float = 0.0
    ttft_count: int = 0
    latencies: deque[int] = field(default_factory=lambda: deque(maxlen=LATENCY_WINDOW))


def compute_cost(usage: Usage, price: Price | None) -> float | None:
    """§07 的成本公式：价格缺失时返回 None（成本留空，但价格版本照记）。

    （输入 − 缓存命中）× 输入价 + 缓存命中 × 缓存读价 + 缓存写入 × 缓存写价 + 输出 × 输出价，
    推理 token 计入输出。缓存命中数被夹到输入以内，避免厂商数据不一致时算出负成本。

    缓存写入按 TTL 分档时（Kimi / Anthropic 回报 5min / 1h 两档），两档各按自己的
    单价算；没有分档价（`cached_write_5m`/`cached_write_1h` 都为 0）时整笔仍按
    `cached_write`，所以没拆 TTL 的厂商口径不变。
    """
    if price is None:
        return None
    cached = min(usage.cached_tokens, usage.input_tokens)
    output = usage.output_tokens + usage.reasoning_tokens
    total = (
        (usage.input_tokens - cached) * price.input
        + cached * price.cached_read
        + output * price.output
    )
    if price.cached_write_5m or price.cached_write_1h:
        # 两档之和不超过总缓存写入数：多出来的（厂商口径不一致）按 cached_write 计。
        five = min(usage.cache_write_5m_tokens, usage.cache_write_tokens)
        hour = min(usage.cache_write_1h_tokens, usage.cache_write_tokens - five)
        rest = usage.cache_write_tokens - five - hour
        total += five * price.cached_write_5m + hour * price.cached_write_1h
        total += rest * price.cached_write
    else:
        total += usage.cache_write_tokens * price.cached_write
    return total / 1_000_000


@dataclass(frozen=True)
class PricingBook:
    """合并后的价目表 + 它的元信息（版本、币种、汇率）。"""

    models: dict[str, Price] = field(default_factory=dict)
    #: 内置价目表的版本（`YYYY-MM-DD`），写进 usage_events.price_version
    version: str = ""
    #: 分档规则版本：价目表里有任何 `tiers:` / `peak:` 就必须写它，会拼进 price_version
    tier_version: str = ""
    #: 内置价目表声明的币种；插件配置显式给了 currency 时以配置为准
    currency: str | None = None
    #: 美元等外币标价折算成本币的汇率（仅兜底外国模型时用）
    exchange_rates: dict[str, float] = field(default_factory=dict)
    #: 每个型号的每个字段来自哪一层（`builtin` / `budgets` / `plugin`）。
    #: 只给人看（界面上标「这行的 output 是 budgets.yaml 改的」），不参与计算。
    origins: dict[str, dict[str, str]] = field(default_factory=dict)

    def combined_version(self) -> str:
        """`version` + 分档规则版本 → 写进 `price_version` 的口径。

        带 `tiers:` / `peak:` 的价目表必须同时写 `tier_version`：档位规则一改，
        历史账里的钱就换了算法，只有把规则版本也编码进去才能复现当时的账。
        """
        if not self.tier_version:
            return self.version
        if not self.version:
            return f"tier.{self.tier_version}"
        return f"{self.version}+tier.{self.tier_version}"

    def has_tier_rules(self) -> bool:
        """价目表里有没有任何 `tiers:` / `peak:`（有就必须写 `tier_version`）。"""
        return any(price.tiers or price.peak is not None for price in self.models.values())


def _budgets_file(config: Any) -> Path | None:
    """`budgets.yaml` 的位置：优先用配置对象的 `budgets_path`，退回 `budgets_file`。

    兼容不带 `budgets_path` 的第三方 `KernelConfig`（老版本内核）。
    """
    path = getattr(config, "budgets_path", None)
    if path is None:
        path = getattr(config, "budgets_file", None)
    return Path(path) if path is not None else None


def default_pricing_book() -> Path | None:
    """随代码发布的内置价目表路径；找不到（例如被裁剪的安装）时返回 None。"""
    try:
        import portico
    except ImportError:
        return None
    module_file = getattr(portico, "__file__", None)
    if not module_file:
        return None
    path = Path(module_file).parent / "kernel" / "pricing_book.yaml"
    return path if path.is_file() else None


def load_pricing(
    config_pricing: dict[str, dict[str, Any]],
    budgets_file: Path | None,
    book_path: Path | str | None = None,
) -> PricingBook:
    """三层合并价格表，后层按字段覆盖前层。

    优先级：内置价目表 ``pricing_book.yaml`` < ``budgets.yaml`` 的 ``pricing:`` 段
    < 插件配置 ``plugins.meter.sqlite.config.pricing``。只写一个字段就只改那个字段
    （例如只写 ``output``，输入价与缓存价沿用下层）。

    ``book_path`` 留空用随代码发布的价目表；读不到时降级为空表（不影响记账，
    只是成本留空），并把版本留给上层配置。
    """
    merged: dict[str, dict[str, Any]] = {}
    origins: dict[str, dict[str, str]] = {}
    version = ""
    tier_version = ""
    book_currency: str | None = None
    exchange_rates: dict[str, float] = {}

    def _merge(rows: dict[str, Any], layer: str) -> None:
        """按字段覆盖；同时记住每个字段最后是被哪一层改写的。"""
        for key, value in rows.items():
            if not isinstance(value, dict):
                continue
            name = str(key)
            merged.setdefault(name, {}).update(value)
            slot = origins.setdefault(name, {})
            for field_name in value:
                slot[str(field_name)] = layer

    path = Path(book_path).expanduser() if book_path is not None else default_pricing_book()
    document: Any = None
    if path is not None and path.is_file():
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            document = None
    section = document.get("pricing_book") if isinstance(document, dict) else None
    if isinstance(section, dict):
        version = str(section.get("version") or "")
        tier_version = str(section.get("tier_version") or "")
        currency_value = section.get("currency")
        if isinstance(currency_value, str) and currency_value.strip():
            book_currency = currency_value.strip().upper()
        rates = section.get("exchange_rates")
        if isinstance(rates, dict):
            for code, rate in rates.items():
                try:
                    exchange_rates[str(code).strip().upper()] = float(rate)
                except (TypeError, ValueError):
                    continue
        models = section.get("models")
        if isinstance(models, dict):
            _merge(models, "builtin")

    if budgets_file is not None:
        budgets = Path(budgets_file).expanduser()
        if budgets.is_file():
            try:
                document = yaml.safe_load(budgets.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                document = {}
            if isinstance(document, dict):
                # 部署自带价目表版本：`budgets.yaml` 里改了价就必须换版本号，否则
                # 历史账里同一个 `price_version` 对应两套价格（`cost_snapshots` 会撞
                # 唯一键，也复现不出当时的钱）。界面写回时一并写这两行。
                if str(document.get("pricing_version") or "").strip():
                    version = str(document["pricing_version"]).strip()
                if str(document.get("pricing_tier_version") or "").strip():
                    tier_version = str(document["pricing_tier_version"]).strip()
            section = document.get("pricing") if isinstance(document, dict) else None
            if isinstance(section, dict):
                _merge(section, "budgets")
    _merge(config_pricing, "plugin")
    return PricingBook(
        models={key: Price.from_mapping(value) for key, value in merged.items()},
        version=version,
        tier_version=tier_version,
        currency=book_currency,
        exchange_rates=exchange_rates,
        origins=origins,
    )


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF  # 基本区
        or 0x3400 <= code <= 0x4DBF  # 扩展 A
        or 0xF900 <= code <= 0xFAFF  # 兼容表意
        or 0x3000 <= code <= 0x303F  # CJK 标点
        or 0xFF00 <= code <= 0xFFEF  # 全角
    )


def rough_token_count(text: str) -> int:
    """兜底估算：CJK 逐字 1 token，其余非 ASCII 字符 1 token，ASCII 每 4 字符 1 token。"""
    cjk = 0
    ascii_chars = 0
    other = 0
    for ch in text:
        if ch.isascii():
            ascii_chars += 1
        elif _is_cjk(ch):
            cjk += 1
        else:
            other += 1
    return int(math.ceil(cjk + other + ascii_chars / 4))


def request_text(req: CanonicalRequest) -> str:
    """请求侧文本：条目 + 注入的系统块。"""
    parts = [item.text() for item in req.items]
    parts.extend(block.text for block in req.system_blocks)
    return "\n".join(part for part in parts if part)


def response_text(resp: CanonicalResponse) -> str:
    """响应侧文本：已生成的条目。"""
    return "\n".join(item.text() for item in resp.items if item.text())


_counter_holder: list[Callable[..., int] | None] = []
_counter_event = threading.Event()


def _load_counter() -> None:
    """导入 LiteLLM 并取它的分词器（只做一次）。"""
    counter: Callable[..., int] | None = None
    try:
        # 插件没有出网权限：禁用 LiteLLM 导入时的价格表联网刷新，只用本地映射
        os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
        import litellm

        counter = getattr(litellm, "token_counter", None)
        if counter is not None:
            try:
                counter(model="gpt-4o", text="a")  # 预热分词器，别让第一次请求替它买单
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        counter = None
    _counter_holder.append(counter)
    _counter_event.set()


def preload_counter() -> None:
    """后台预热分词器：导入 LiteLLM 要十几秒，不能占住请求路径。"""
    if _counter_holder or _counter_event.is_set():
        return
    threading.Thread(target=_load_counter, name="portico-meter-litellm", daemon=True).start()


def litellm_counter(timeout: float = 0.0) -> Callable[..., int] | None:
    """取 LiteLLM 的分词器；超时或不可用时返回 None（调用方改用粗略估算）。"""
    if _counter_holder:
        return _counter_holder[0]
    if timeout > 0 and _counter_event.wait(timeout):
        return _counter_holder[0] if _counter_holder else None
    return None


def count_tokens(counter: Callable[..., int] | None, model: str, text: str) -> int:
    """优先用 LiteLLM 的分词器，失败则回退到粗略估算。"""
    if counter is not None:
        try:
            return int(counter(model=model, text=text))
        except Exception:  # noqa: BLE001
            pass
    return rough_token_count(text)


def _iso(moment: datetime) -> str:
    """统一的 ISO8601 UTC 表示（定长微秒，方便按字符串比较时间范围）。"""
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def parse_time(value: Any, *, end: bool = False) -> datetime | None:
    """解析时间过滤条件：ISO 日期/时间、纪元秒或相对时间（如 "7d"）。

    相对时间一律是"距今 N"，与 `since`/`until` 的方向无关。
    只给日期时，`since` 取当天零点，`until` 取当天末尾。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
        return moment.astimezone(UTC)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), UTC)
    text = str(value).strip()
    if not text:
        return None
    match = _RELATIVE_RE.match(text.lower())
    if match:
        amount = int(match.group(1))
        return datetime.now(UTC) - _RELATIVE_UNITS[match.group(2)] * amount
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    moment = moment.astimezone(UTC)
    if end and len(text) <= 10:
        moment = moment.replace(hour=23, minute=59, second=59, microsecond=999999)
    return moment


def percentile95(samples: list[int]) -> float | None:
    """最近秩法取 p95（近似：只统计分组内最近的 `LATENCY_WINDOW` 个样本）。"""
    if not samples:
        return None
    ordered = sorted(samples)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return float(ordered[index])


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _where(filters: dict[str, Any]) -> tuple[list[str], list[Any]]:
    """把过滤条件翻译成 SQL 片段（参数化，不拼字符串）。"""
    clauses: list[str] = []
    params: list[Any] = []
    since = parse_time(filters.get("since"))
    until = parse_time(filters.get("until"), end=True)
    if since is not None:
        clauses.append("ts >= ?")
        params.append(_iso(since))
    if until is not None:
        clauses.append("ts <= ?")
        params.append(_iso(until))
    for column in FILTER_COLUMNS:
        value = filters.get(column)
        if value is not None:
            clauses.append(f"{column} = ?")
            params.append(value)
    return clauses, params


class SqliteMeter:
    """`meter` 能力的实现：落库、日汇总维护、查询与聚合。"""

    def __init__(
        self,
        conn: sqlite3.Connection,
        pricing: dict[str, Price],
        price_version: str,
        *,
        currency: str = "CNY",
        estimate: bool = True,
        publish: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        book: PricingBook | None = None,
    ) -> None:
        self._conn = conn
        self._pricing = pricing
        self._price_version = price_version
        self._currency = (currency or "CNY").upper()
        self._estimate = estimate
        self._publish = publish
        self._book = book or PricingBook(models=pricing)
        self._lock = asyncio.Lock()
        self._groups: dict[tuple[str, str, str, str, str, str], _GroupAgg] = {}

    # ---------- 写入 ----------

    async def record(self, record: UsageRecord) -> None:
        """记一条用量（request_id 幂等：重复记录直接忽略）。"""
        await self._write(record)

    def price_for(
        self,
        provider: str,
        model: str,
        usage: Usage | None = None,
        ts: datetime | None = None,
    ) -> Price | None:
        """按 `provider/model` 查价格并选好档；没有配置就是 None。

        `usage` 用来选长度档，`ts` 用来判分时档；两者缺省时给基础档（只问「这个型号
        多少钱」，不落到具体一次调用）。`compute_cost` 拿到的永远是选好档的价格。
        """
        price = self._pricing.get(f"{provider}/{model}")
        if price is None:
            return None
        return price.resolve(usage, ts)

    @property
    def currency(self) -> str:
        """价格与 cost 字段的币种。"""
        return self._currency

    @property
    def price_version(self) -> str:
        """价目表版本（`YYYY-MM-DD`）：写进每条记录，改价后旧账仍能对上号。"""
        return self._price_version

    def pricing_snapshot(self, models: Iterable[str] | None = None) -> dict[str, Any]:
        """导出合并后的价目表，给设置界面看（也用于写回 `budgets.yaml` 前核对）。

        `models` 是注册表里实际在用的 `provider/model` 清单：有部署却没配价的型号
        单独列出来（界面提示「这些型号记 NULL」），不影响已配价的行。
        """
        book = self._book
        rows = [
            {
                "key": key,
                "rates": {name: getattr(price, name) for name in _RATE_KEYS},
                "source": price.source,
                "tiers": [tier.to_mapping() for tier in price.tiers],
                "peak": price.peak.to_mapping() if price.peak is not None else None,
                # 每个字段最后被哪一层改写（builtin / budgets / plugin）
                "origins": dict(book.origins.get(key, {})),
            }
            for key, price in sorted(book.models.items())
        ]
        unpriced = sorted(key for key in (models or ()) if key not in book.models)
        return {
            "price_version": self._price_version,
            "version": book.version,
            "tier_version": book.tier_version,
            "currency": self._currency,
            "book_currency": book.currency,
            "exchange_rates": dict(book.exchange_rates),
            "has_tier_rules": book.has_tier_rules(),
            "rows": rows,
            "unpriced": unpriced,
        }

    async def _write(self, record: UsageRecord) -> bool:
        cost = record.cost_usd
        if cost is None:
            cost = compute_cost(
                record.usage,
                self.price_for(record.provider, record.model, record.usage, record.ts),
            )
        # 有成本就带币种：账单不能只给一个数字，历史行（NULL）按当时的 USD 口径解释。
        currency = (record.cost_currency or self._currency) if cost is not None else None
        record = record.model_copy(
            update={
                "cost_usd": cost,
                "cost_currency": currency,
                "price_version": record.price_version or self._price_version,
            }
        )
        row = self._row(record)
        async with self._lock:
            with self._conn:
                group = self._group(row)
                cursor = self._conn.execute(
                    "INSERT OR IGNORE INTO usage_events ("
                    " request_id, ts, trace_id, conversation_id, task_id, node_id,"
                    " client, endpoint, alias, provider, model, input_tokens, output_tokens,"
                    " reasoning_tokens, cached_tokens, cache_write_tokens,"
                    " cache_write_5m_tokens, cache_write_1h_tokens, usage_source,"
                    " cost_usd, cost_currency, price_version, injected_memory_tokens,"
                    " injected_kb_tokens, ttft_ms, latency_ms, status, retries"
                    ") VALUES ("
                    " :request_id, :ts, :trace_id, :conversation_id, :task_id, :node_id,"
                    " :client, :endpoint, :alias, :provider, :model, :input_tokens, :output_tokens,"
                    " :reasoning_tokens, :cached_tokens, :cache_write_tokens,"
                    " :cache_write_5m_tokens, :cache_write_1h_tokens, :usage_source,"
                    " :cost_usd, :cost_currency, :price_version, :injected_memory_tokens,"
                    " :injected_kb_tokens, :ttft_ms, :latency_ms, :status, :retries"
                    ")",
                    row,
                )
                if cursor.rowcount == 0:
                    return False  # request_id 重复：忽略，日汇总也不重复累加
                self._apply(group, row)
                self._upsert_daily(row, group)
        if self._publish is not None:
            await self._publish("usage.recorded", record.model_dump())
        return True

    @staticmethod
    def _row(record: UsageRecord) -> dict[str, Any]:
        usage = record.usage
        return {
            "request_id": record.request_id,
            "ts": _iso(record.ts),
            "trace_id": record.trace_id,
            "conversation_id": record.conversation_id,
            "task_id": record.task_id,
            "node_id": record.node_id,
            "client": record.client,
            "endpoint": record.endpoint,
            "alias": record.alias,
            "provider": record.provider,
            "model": record.model,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            "cached_tokens": usage.cached_tokens,
            "cache_write_tokens": usage.cache_write_tokens,
            "cache_write_5m_tokens": usage.cache_write_5m_tokens,
            "cache_write_1h_tokens": usage.cache_write_1h_tokens,
            "usage_source": usage.source,
            "cost_usd": record.cost_usd,
            "cost_currency": record.cost_currency,
            "price_version": record.price_version,
            "injected_memory_tokens": usage.injected_memory_tokens,
            "injected_kb_tokens": usage.injected_kb_tokens,
            "ttft_ms": record.ttft_ms,
            "latency_ms": record.latency_ms,
            "status": record.status,
            "retries": record.retries,
        }

    def _group(self, row: dict[str, Any]) -> _GroupAgg:
        """取分组聚合状态；首次遇到该分组时从库里回填已有样本。"""
        day = row["ts"][:10]
        # SQLite 的唯一索引把 NULL 视为互不相等，主键列统一存空串，日汇总才能命中同一条
        key = (
            day,
            row["alias"] or "",
            row["provider"],
            row["model"],
            row["client"] or "",
            row["task_id"] or "",
        )
        group = self._groups.get(key)
        if group is None:
            group = _GroupAgg()
            self._seed(group, row)
            if len(self._groups) >= GROUP_CACHE_LIMIT:
                self._groups.clear()  # 分组太多时整体重建，状态会从库里回填
            self._groups[key] = group
        return group

    def _seed(self, group: _GroupAgg, row: dict[str, Any]) -> None:
        """用库里已有的明细回填分组状态（重启后也不会把平均值算错）。"""
        day = row["ts"][:10]
        next_day = (datetime.fromisoformat(day) + timedelta(days=1)).date().isoformat()
        cursor = self._conn.execute(
            "SELECT ttft_ms, latency_ms FROM usage_events"
            " WHERE alias IS ? AND provider IS ? AND model IS ? AND client IS ? AND task_id IS ?"
            "   AND ts >= ? AND ts < ?",
            (
                row["alias"],
                row["provider"],
                row["model"],
                row["client"],
                row["task_id"],
                f"{day}T00:00:00.000000+00:00",
                f"{next_day}T00:00:00.000000+00:00",
            ),
        )
        for ttft_ms, latency_ms in cursor:
            if ttft_ms is not None:
                group.ttft_sum += ttft_ms
                group.ttft_count += 1
            if latency_ms is not None:
                group.latencies.append(latency_ms)

    @staticmethod
    def _apply(group: _GroupAgg, row: dict[str, Any]) -> None:
        if row["ttft_ms"] is not None:
            group.ttft_sum += row["ttft_ms"]
            group.ttft_count += 1
        if row["latency_ms"] is not None:
            group.latencies.append(row["latency_ms"])

    def _upsert_daily(self, row: dict[str, Any], group: _GroupAgg) -> None:
        day = row["ts"][:10]
        avg_ttft = group.ttft_sum / group.ttft_count if group.ttft_count else None
        p95_latency = percentile95(list(group.latencies))
        # NULL 传播：没配价的请求不能把这一组的成本拉成 0（0 是「免费」的意思）。
        # 全组都没价 → cost_usd 保持 NULL；部分有价 → 记有价之和，另记未计价条数。
        unpriced = 0 if row["cost_usd"] is not None else 1
        self._conn.execute(
            "INSERT INTO usage_daily ("
            " day, alias, provider, model, client, task_id, requests, input_tokens,"
            " output_tokens, cached_tokens, cost_usd, cost_currency, unpriced_requests,"
            " avg_ttft_ms, p95_latency_ms, errors"
            ") VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(day, alias, provider, model, client, task_id) DO UPDATE SET"
            "  requests = requests + 1,"
            "  input_tokens = usage_daily.input_tokens + excluded.input_tokens,"
            "  output_tokens = usage_daily.output_tokens + excluded.output_tokens,"
            "  cached_tokens = usage_daily.cached_tokens + excluded.cached_tokens,"
            "  cost_usd = CASE WHEN excluded.cost_usd IS NULL THEN usage_daily.cost_usd"
            "    ELSE COALESCE(usage_daily.cost_usd, 0) + excluded.cost_usd END,"
            "  cost_currency = COALESCE(excluded.cost_currency, usage_daily.cost_currency),"
            "  unpriced_requests = usage_daily.unpriced_requests + excluded.unpriced_requests,"
            "  avg_ttft_ms = COALESCE(excluded.avg_ttft_ms, usage_daily.avg_ttft_ms),"
            "  p95_latency_ms = COALESCE(excluded.p95_latency_ms, usage_daily.p95_latency_ms),"
            "  errors = usage_daily.errors + excluded.errors",
            (
                day,
                row["alias"] or "",
                row["provider"],
                row["model"],
                row["client"] or "",
                row["task_id"] or "",
                row["input_tokens"],
                row["output_tokens"],
                row["cached_tokens"],
                row["cost_usd"],
                row["cost_currency"],
                unpriced,
                avg_ttft,
                p95_latency,
                1 if row["status"] == "failed" else 0,
            ),
        )

    # ---------- 对账 ----------

    async def reprice(
        self,
        *,
        since: Any = None,
        until: Any = None,
        dry_run: bool = False,
        force: bool = False,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """按当前价目表重算历史明细，结果**追加**进 `cost_snapshots`（只追加不 UPDATE）。

        `usage_events` 是当时的账：改价后不能回头改它，否则「当时花了多少」就查不出来。
        这里按现在的价目表再算一遍，另存一份快照，两份并排看：差额就是价目表改动的
        影响面。`dry_run` 只算不写；默认跳过已经存过同一价目表版本的明细（`force`
        重算并覆盖同版本快照）。`limit` 限制本次处理条数，方便大库分批跑。

        当前表里没配价的明细只计数、不落快照：否则「同一版本已算过」会挡住以后补价
        后的重算（同版本只留一份快照）。补上价之后重跑就能把它们算进来。
        """
        start = parse_time(since)
        end = parse_time(until, end=True)
        clauses: list[str] = []
        params: list[Any] = []
        if start is not None:
            clauses.append("e.ts >= ?")
            params.append(_iso(start))
        if end is not None:
            clauses.append("e.ts <= ?")
            params.append(_iso(end))
        if not force and not dry_run:
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM cost_snapshots s"
                " WHERE s.request_id = e.request_id AND s.price_version = ?)"
            )
            params.append(self._price_version)
        sql = (
            "SELECT e.request_id, e.ts, e.provider, e.model, e.input_tokens, e.output_tokens,"
            " e.reasoning_tokens, e.cached_tokens, e.cache_write_tokens,"
            " e.cache_write_5m_tokens, e.cache_write_1h_tokens, e.cost_usd, e.price_version"
            " FROM usage_events e"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY e.ts ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = [dict(row) for row in self._conn.execute(sql, params)]

        snapshots: list[dict[str, Any]] = []
        unpriced = 0
        changed = 0
        cost_before = 0.0
        cost_after = 0.0
        created_at = _iso(datetime.now(UTC))
        stats: dict[str, dict[str, Any]] = {}
        for row in rows:
            usage = Usage(
                input_tokens=row["input_tokens"] or 0,
                output_tokens=row["output_tokens"] or 0,
                reasoning_tokens=row["reasoning_tokens"] or 0,
                cached_tokens=row["cached_tokens"] or 0,
                cache_write_tokens=row["cache_write_tokens"] or 0,
                cache_write_5m_tokens=row["cache_write_5m_tokens"] or 0,
                cache_write_1h_tokens=row["cache_write_1h_tokens"] or 0,
            )
            moment = parse_time(row["ts"]) or datetime.now(UTC)
            price = self.price_for(row["provider"], row["model"], usage, moment)
            cost = compute_cost(usage, price)
            before = row["cost_usd"]
            if before is not None:
                cost_before += float(before)
            if cost is None:
                # 没配价的行不落快照：否则「同一版本已经算过」会挡住以后补价后的重算
                # （同版本只留一份快照）。这类行每次 reprice 都会重新尝试，补上价就自动算进来。
                unpriced += 1
            else:
                cost_after += cost
                if before is None or abs(cost - float(before)) > 1e-12:
                    changed += 1
                snapshots.append(
                    {
                        "request_id": row["request_id"],
                        "price_version": self._price_version,
                        "cost_usd": cost,
                        "cost_currency": self._currency,
                        "created_at": created_at,
                    }
                )
            # 按「原来的价目表版本」分组统计，一眼看出是哪次改价造成的差额。
            bucket = stats.setdefault(
                str(row["price_version"] or "unknown"),
                {"requests": 0, "cost_before": 0.0, "cost_after": 0.0, "unpriced": 0},
            )
            bucket["requests"] += 1
            bucket["cost_before"] += float(before or 0.0)
            bucket["cost_after"] += float(cost or 0.0)
            if cost is None:
                bucket["unpriced"] += 1
        written = 0
        if not dry_run and snapshots:
            async with self._lock:
                with self._conn:
                    for item in snapshots:
                        if force:
                            self._conn.execute(
                                "DELETE FROM cost_snapshots"
                                " WHERE request_id = ? AND price_version = ?",
                                (item["request_id"], item["price_version"]),
                            )
                        cursor = self._conn.execute(
                            "INSERT OR IGNORE INTO cost_snapshots ("
                            " request_id, price_version, cost_usd, cost_currency, created_at"
                            ") VALUES (:request_id, :price_version, :cost_usd,"
                            " :cost_currency, :created_at)",
                            item,
                        )
                        written += cursor.rowcount
        return {
            "price_version": self._price_version,
            "currency": self._currency,
            "since": since,
            "until": until,
            "dry_run": dry_run,
            "scanned": len(rows),
            "written": written,
            "unpriced_requests": unpriced,
            "changed": changed,
            "cost_before": cost_before,
            "cost_after": cost_after,
            "delta": cost_after - cost_before,
            "groups": stats,
            # 明细一直带上：CLI 只打印摘要，需要逐条核对的人拿 JSON 也能看到。
            "snapshots": snapshots,
        }

    async def snapshots(self, **filters: Any) -> list[dict[str, Any]]:
        """读对账快照（新→旧），可与 usage_events 按 request_id 并排比对。"""
        clauses: list[str] = []
        params: list[Any] = []
        for column in ("request_id", "price_version"):
            value = filters.get(column)
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        sql = "SELECT * FROM cost_snapshots"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, id DESC"
        limit = filters.get("limit")
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [dict(row) for row in self._conn.execute(sql, params)]

    async def reconciliation(self, **filters: Any) -> list[dict[str, Any]]:
        """对账并排视图：快照与**原账**（usage_events）按 request_id 对齐。

        界面要在同一行看到「当时记的钱 / 按新表算的钱 / 差额」，分两次查再前端拼
        容易错位，这里一次 JOIN 出来。按快照的 created_at 倒序（最近一次对账在最前）。
        """
        clauses: list[str] = []
        params: list[Any] = []
        if filters.get("price_version") is not None:
            clauses.append("s.price_version = ?")
            params.append(filters["price_version"])
        if filters.get("request_id") is not None:
            clauses.append("s.request_id = ?")
            params.append(filters["request_id"])
        start = parse_time(filters.get("since"))
        end = parse_time(filters.get("until"), end=True)
        if start is not None:
            clauses.append("s.created_at >= ?")
            params.append(_iso(start))
        if end is not None:
            clauses.append("s.created_at <= ?")
            params.append(_iso(end))
        sql = (
            "SELECT s.request_id, s.price_version, s.cost_usd, s.cost_currency, s.created_at,"
            " e.ts, e.provider, e.model, e.alias,"
            " e.input_tokens, e.output_tokens, e.reasoning_tokens,"
            " e.cached_tokens, e.cache_write_tokens,"
            " e.cache_write_5m_tokens, e.cache_write_1h_tokens,"
            " e.cost_usd AS cost_before, e.price_version AS price_version_before"
            " FROM cost_snapshots s"
            " LEFT JOIN usage_events e ON e.request_id = s.request_id"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY s.created_at DESC, s.id DESC"
        limit = filters.get("limit")
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = []
        for row in self._conn.execute(sql, params):
            item = dict(row)
            before = item.get("cost_before")
            after = item.get("cost_usd")
            item["delta"] = (
                float(after) - float(before) if before is not None and after is not None else None
            )
            rows.append(item)
        return rows

    # ---------- 查询 ----------

    async def query(self, **filters: Any) -> list[dict[str, Any]]:
        """查明细（usage_events），返回字典列表，按时间倒序。"""
        clauses, params = _where(filters)
        sql = "SELECT * FROM usage_events"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY ts DESC"
        limit = filters.get("limit")
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [dict(row) for row in self._conn.execute(sql, params)]

    async def summary(self, **filters: Any) -> dict[str, Any]:
        """按 group_by 聚合：model / alias / client / task / day。"""
        group_by = str(filters.get("group_by") or "model")
        expression = GROUP_EXPRESSIONS.get(group_by)
        if expression is None:
            raise ValueError(
                f"未知的 group_by：{group_by}（可选：{'、'.join(sorted(GROUP_EXPRESSIONS))}）"
            )
        clauses, params = _where(filters)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        # 成本列不加 COALESCE：SUM 全为 NULL 时结果就是 NULL，表示「这些请求都没配价」。
        # 免费型号的 0 会正常累加成 0——0 与 NULL 必须能分辨出来。
        rows = self._conn.execute(
            "SELECT " + expression + " AS grp,"
            " COUNT(*) AS requests,"
            " COALESCE(SUM(input_tokens), 0) AS input_tokens,"
            " COALESCE(SUM(output_tokens), 0) AS output_tokens,"
            " COALESCE(SUM(cached_tokens), 0) AS cached_tokens,"
            " SUM(cost_usd) AS cost_usd,"
            " SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced_requests,"
            " SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS errors,"
            " AVG(ttft_ms) AS avg_ttft_ms"
            " FROM usage_events" + where + " GROUP BY grp ORDER BY requests DESC, grp",
            params,
        ).fetchall()
        total = self._conn.execute(
            "SELECT COUNT(*) AS requests,"
            " COALESCE(SUM(input_tokens), 0) AS input_tokens,"
            " COALESCE(SUM(output_tokens), 0) AS output_tokens,"
            " COALESCE(SUM(cached_tokens), 0) AS cached_tokens,"
            " SUM(cost_usd) AS cost_usd,"
            " SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced_requests,"
            " SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS errors,"
            " AVG(ttft_ms) AS avg_ttft_ms"
            " FROM usage_events" + where,
            params,
        ).fetchone()
        groups = [
            {
                "key": row["grp"],
                "requests": row["requests"],
                "input_tokens": row["input_tokens"],
                "output_tokens": row["output_tokens"],
                "cached_tokens": row["cached_tokens"],
                "cost_usd": row["cost_usd"],
                "unpriced_requests": row["unpriced_requests"] or 0,
                "errors": row["errors"],
                "avg_ttft_ms": row["avg_ttft_ms"],
            }
            for row in rows
        ]
        return {
            "group_by": group_by,
            "filters": {
                "since": filters.get("since"),
                "until": filters.get("until"),
                **{column: filters.get(column) for column in FILTER_COLUMNS},
            },
            "totals": {
                "requests": total["requests"],
                "input_tokens": total["input_tokens"],
                "output_tokens": total["output_tokens"],
                "cached_tokens": total["cached_tokens"],
                "cost_usd": total["cost_usd"],
                "currency": self._currency,
                "unpriced_requests": total["unpriced_requests"] or 0,
                "errors": total["errors"],
                "avg_ttft_ms": total["avg_ttft_ms"],
            },
            "groups": groups,
        }

    async def daily(self, **filters: Any) -> list[dict[str, Any]]:
        """读日汇总（usage_daily）：报表与用量页直接用它。"""
        clauses: list[str] = []
        params: list[Any] = []
        since = parse_time(filters.get("since"))
        until = parse_time(filters.get("until"), end=True)
        if since is not None:
            clauses.append("day >= ?")
            params.append(since.date().isoformat())
        if until is not None:
            clauses.append("day <= ?")
            params.append(until.date().isoformat())
        for column in ("alias", "provider", "model", "client", "task_id"):
            value = filters.get(column)
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        sql = "SELECT * FROM usage_daily"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY day DESC, requests DESC"
        rows = []
        for row in self._conn.execute(sql, params):
            item = dict(row)
            for column in ("alias", "client", "task_id"):
                if item.get(column) == "":
                    item[column] = None
            rows.append(item)
        return rows


class Plugin(PluginBase):
    """meter.sqlite：把每次调用的 token、成本与时延落进 SQLite。"""

    config_model = Config

    def __init__(self) -> None:
        self._cfg: Config | None = None
        self._conn: sqlite3.Connection | None = None
        self._meter: SqliteMeter | None = None
        self._pending: dict[str, dict[str, Any]] = {}

    async def setup(self, ctx: Any) -> None:
        cfg: Config = ctx.config
        self._cfg = cfg
        conn = ctx.storage.sqlite(name=cfg.db_name) if cfg.db_name else ctx.storage.sqlite()
        migrate(conn, ctx.plugin_id, MIGRATIONS_DIR)
        self._conn = conn
        book = load_pricing(
            cfg.pricing,
            _budgets_file(ctx.runtime.config),
            cfg.pricing_book or None,
        )
        # 版本号：插件配置显式写了就用它（运维对账口径），否则用内置价目表的 version。
        # 币种同理：配置优先，其次价目表声明的币种，最后兜底 CNY。
        version = cfg.price_version or book.combined_version()
        if book.has_tier_rules() and not book.tier_version and not cfg.price_version:
            # 有档位规则却没写规则版本：历史账只能「大概是那天算的」，明确喊一声。
            ctx.logger.warning(
                "价目表带 tiers/peak 但没写 tier_version：price_version 无法区分档位规则版本"
            )
        self._meter = SqliteMeter(
            conn,
            book.models,
            version or "unknown",
            currency=cfg.currency or book.currency or "CNY",
            estimate=cfg.estimate,
            publish=ctx.events.publish,
            book=book,
        )
        ctx.capabilities.provide("meter", self._meter)
        ctx.events.subscribe("request.started", self._on_request_started)
        preload_counter()

    async def teardown(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        self._meter = None

    # ---------- 钩子 ----------

    @hook("on_llm_post")
    async def on_llm_post(self, req: CanonicalRequest, resp: CanonicalResponse) -> None:
        """响应结束（含 cancelled / failed）时记账：已产生的 token 照算。"""
        meter = self._meter
        if meter is None:
            return
        request_id = resp.request_id or req.id
        context = self._pending.pop(request_id, None) or {}
        usage = resp.usage
        if self._needs_estimate(resp):
            usage = await self._estimate(req, resp)
        deployment = req.deployment
        # 一次调用只取一个时间点：算钱（分时档）与落库用同一个 ts，对账才不会有边界差。
        moment = datetime.now(UTC)
        # 把成本写回响应：api.v1 落库的 usage_json 与 turn 卡片上的费用都读它。
        # （meter 的 cost 列保留同名，币种由 pricing.currency 决定。）
        if usage.cost_usd is None:
            # 选档要用这次调用的 usage（长度档）与时间（分时档），与落库口径一致。
            price = meter.price_for(
                resp.provider or (deployment.provider if deployment else "unknown"),
                resp.model or (deployment.model if deployment else "unknown"),
                usage,
                moment,
            )
            if price is not None:
                target = resp.usage if usage is resp.usage else usage
                target.cost_usd = compute_cost(usage, price)
                target.cost_currency = meter.currency
                # 版本取 meter 生效的那个（插件配置 > 价目表 version），与落库口径一致。
                target.price_version = getattr(meter, "price_version", None)
        record = UsageRecord(
            request_id=request_id,
            ts=moment,
            trace_id=req.trace_id,
            conversation_id=req.conversation_id or context.get("conversation_id"),
            task_id=_as_str(req.metadata.get("task_id")),
            node_id=_as_str(req.metadata.get("node_id")),
            client=context.get("client") or _as_str(req.metadata.get("client")),
            endpoint=context.get("endpoint") or _as_str(req.metadata.get("endpoint")),
            alias=self._alias(req, resp),
            provider=resp.provider or (deployment.provider if deployment else None) or "unknown",
            model=resp.model or (deployment.model if deployment else None) or "unknown",
            usage=usage,
            status=resp.status,
            ttft_ms=resp.ttft_ms,
            latency_ms=resp.latency_ms,
            retries=max(0, (resp.attempts or 1) - 1),
        )
        await meter.record(record)

    # ---------- 内部 ----------

    def _alias(self, req: CanonicalRequest, resp: CanonicalResponse) -> str | None:
        """别名：优先取响应里的；没有部署信息时请求里的 model 还是别名。"""
        if resp.alias:
            return resp.alias
        if req.deployment is None:
            return req.model or None
        return None

    def _needs_estimate(self, resp: CanonicalResponse) -> bool:
        cfg = self._cfg
        usage = resp.usage
        return bool(
            cfg is not None
            and cfg.estimate
            and usage.source == "provider"
            and usage.input_tokens == 0
            and usage.output_tokens == 0
            and (resp.items or resp.status == "cancelled")
        )

    async def _estimate(self, req: CanonicalRequest, resp: CanonicalResponse) -> Usage:
        """厂商没给 usage 时本地估算，并把来源标记成 estimated。"""
        provider = resp.provider or ""
        model = resp.model or ""
        target = f"{provider}/{model}" if provider and model else (model or "unknown")
        counter = await asyncio.to_thread(litellm_counter, ESTIMATE_WAIT_S)
        prompt = request_text(req)
        completion = response_text(resp)
        input_tokens, output_tokens = await asyncio.gather(
            asyncio.to_thread(count_tokens, counter, target, prompt),
            asyncio.to_thread(count_tokens, counter, target, completion),
        )
        return resp.usage.model_copy(
            update={
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "source": "estimated",
            }
        )

    def _on_request_started(self, name: str, payload: dict[str, Any]) -> None:
        """缓存入口上下文（client / endpoint），on_llm_post 取走即删。"""
        request_id = payload.get("request_id")
        if not request_id:
            return
        if len(self._pending) >= PENDING_LIMIT:
            for key in list(self._pending)[: len(self._pending) - PENDING_LIMIT + 1]:
                self._pending.pop(key, None)
        self._pending[request_id] = {
            "client": payload.get("client"),
            "endpoint": payload.get("endpoint"),
            "conversation_id": payload.get("conversation_id"),
        }

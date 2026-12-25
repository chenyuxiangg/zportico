"""价目表的形状校验（写 `budgets.yaml` 之前过一遍）。

价目体现在由设置界面维护，写坏一份不会立刻报错——只会让之后每一笔调用都记成
`NULL`（或者更糟：按写错的数字记账）。所以写回之前必须按**白名单**严格校验：

- 键必须是 `provider/model`；
- 单价只能是 `RATE_KEYS` 里那几个字段，必须是非负有限数；
- `tiers:` 的 `when:` 只认四个半开区间条件，整数、非负；
- `peak:` 的 `factor` 必须大于 1（等于 1 等于没配），时区必须真实存在，
  时段写成 `HH:MM-HH:MM` 且起点早于终点，星期 1–7，节假日 `YYYY-MM-DD`。

这里**只**校验形状，不判断「这个价是否合理」。读取侧（`meter_sqlite.load_pricing`）
仍然是宽容的：内置价目表随代码发布，不该因为多写一个注释字段就读不出来。
两边共用同一份 `RATE_KEYS`，避免字段名漂移。
"""

from __future__ import annotations

import math
import re
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

#: 一行价目表里认可的单价字段（每 1M tokens）。顺序固定，界面上也按这个顺序排。
RATE_KEYS = (
    "input",
    "output",
    "cached_read",
    "cached_write",
    "cached_write_5m",
    "cached_write_1h",
)

#: 一行价目表里除单价外认可的字段。
ROW_FIELDS = (*RATE_KEYS, "source", "tiers", "peak")

#: `tiers:` 条目里 `when:` 认可的条件（半开区间，缺省表示不限）。
TIER_CONDITIONS = ("input_lt", "input_gte", "output_lt", "output_gte")

_MODEL_KEY_RE = re.compile(r"^[^\s/]+/[^\s/]+$")
_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class PricingError(ValueError):
    """价目表校验不通过：消息直接给人看（会出现在设置页的错误条里）。"""


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PricingError(f"{where} 必须是数字，收到 {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise PricingError(f"{where} 必须是有限数字，收到 {value!r}")
    if number < 0:
        raise PricingError(f"{where} 不能是负数，收到 {value!r}")
    return number


def _integer(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PricingError(f"{where} 必须是整数，收到 {value!r}")
    if value < 0:
        raise PricingError(f"{where} 不能是负数，收到 {value!r}")
    return value


def _clock(value: Any, where: str) -> int:
    """`HH:MM` → 当天第几分钟（只用于校验与排序，不落盘）。"""
    match = _CLOCK_RE.match(str(value).strip())
    if match is None:
        raise PricingError(f"{where} 必须写成 HH:MM，收到 {value!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 24 or minute > 59 or (hour == 24 and minute):
        raise PricingError(f"{where} 不是合法时刻，收到 {value!r}")
    return hour * 60 + minute


def _clean_tier(item: Any, where: str) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise PricingError(f"{where} 必须是映射")
    unknown = sorted(set(item) - {"when", *RATE_KEYS})
    if unknown:
        raise PricingError(f"{where} 有不认识的字段：{', '.join(unknown)}")

    cleaned: dict[str, Any] = {}
    when = item.get("when")
    if when is not None:
        if not isinstance(when, dict):
            raise PricingError(f"{where}.when 必须是映射")
        bad = sorted(set(when) - set(TIER_CONDITIONS))
        if bad:
            raise PricingError(
                f"{where}.when 只认 {' / '.join(TIER_CONDITIONS)}，收到：{', '.join(bad)}"
            )
        conditions = {
            name: _integer(when[name], f"{where}.when.{name}") for name in TIER_CONDITIONS if name in when
        }
        if conditions:
            cleaned["when"] = conditions

    rates = {name: _number(item[name], f"{where}.{name}") for name in RATE_KEYS if name in item}
    if not rates:
        raise PricingError(f"{where} 至少要写一个单价字段（{' / '.join(RATE_KEYS)}）")
    cleaned.update(rates)
    return cleaned


def _clean_peak(item: Any, where: str) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise PricingError(f"{where} 必须是映射")
    unknown = sorted(set(item) - {"factor", "timezone", "windows", "weekdays", "holidays"})
    if unknown:
        raise PricingError(f"{where} 有不认识的字段：{', '.join(unknown)}")

    factor = _number(item.get("factor"), f"{where}.factor")
    if factor <= 1.0:
        raise PricingError(f"{where}.factor 必须大于 1（等于 1 相当于没配高峰档）")

    timezone = str(item.get("timezone") or "Asia/Shanghai").strip()
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise PricingError(f"{where}.timezone 不是已知时区：{timezone}") from exc

    raw_windows = item.get("windows")
    if not isinstance(raw_windows, list) or not raw_windows:
        raise PricingError(f"{where}.windows 至少给一个时段（HH:MM-HH:MM）")
    windows: list[str] = []
    for index, entry in enumerate(raw_windows):
        start_text, _, end_text = str(entry).partition("-")
        start = _clock(start_text, f"{where}.windows[{index}] 起点")
        end = _clock(end_text, f"{where}.windows[{index}] 终点")
        if start >= end:
            raise PricingError(f"{where}.windows[{index}] 的终点必须晚于起点：{entry!r}")
        windows.append(f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}")

    raw_weekdays = item.get("weekdays", [1, 2, 3, 4, 5])
    if not isinstance(raw_weekdays, list) or not raw_weekdays:
        raise PricingError(f"{where}.weekdays 至少给一天（1=周一 … 7=周日）")
    weekdays: list[int] = []
    for value in raw_weekdays:
        day = _integer(value, f"{where}.weekdays")
        if not 1 <= day <= 7:
            raise PricingError(f"{where}.weekdays 只能是 1–7，收到 {day}")
        if day not in weekdays:
            weekdays.append(day)

    raw_holidays = item.get("holidays") or []
    if not isinstance(raw_holidays, list):
        raise PricingError(f"{where}.holidays 必须是日期列表")
    holidays: list[str] = []
    for value in raw_holidays:
        text = str(value).strip()
        if _DATE_RE.match(text) is None:
            raise PricingError(f"{where}.holidays 要写成 YYYY-MM-DD，收到 {value!r}")
        try:
            date.fromisoformat(text)
        except ValueError as exc:
            raise PricingError(f"{where}.holidays 不是合法日期：{value!r}") from exc
        if text not in holidays:
            holidays.append(text)

    return {
        "factor": factor,
        "timezone": timezone,
        "windows": windows,
        "weekdays": sorted(weekdays),
        "holidays": sorted(holidays),
    }


def _clean_row(key: str, item: Any) -> dict[str, Any]:
    where = key
    if not isinstance(item, dict):
        raise PricingError(f"{where} 必须是映射（单价字段 + 可选的 tiers / peak / source）")
    unknown = sorted(set(item) - set(ROW_FIELDS))
    if unknown:
        raise PricingError(f"{where} 有不认识的字段：{', '.join(unknown)}（可用：{' / '.join(ROW_FIELDS)}）")

    cleaned: dict[str, Any] = {}
    for name in RATE_KEYS:
        if name in item:
            cleaned[name] = _number(item[name], f"{where}.{name}")

    if "source" in item:
        source = item["source"]
        if not isinstance(source, str):
            raise PricingError(f"{where}.source 必须是字符串")
        if source.strip():
            cleaned["source"] = source.strip()

    if "tiers" in item:
        tiers = item["tiers"]
        if not isinstance(tiers, list):
            raise PricingError(f"{where}.tiers 必须是列表")
        if not tiers:
            raise PricingError(f"{where}.tiers 是空列表：要么删掉这个键，要么给一条档位")
        cleaned["tiers"] = [
            _clean_tier(entry, f"{where}.tiers[{index}]") for index, entry in enumerate(tiers)
        ]

    if "peak" in item:
        if item["peak"] is None:
            cleaned["peak"] = None
        else:
            cleaned["peak"] = _clean_peak(item["peak"], f"{where}.peak")

    if not any(name in cleaned for name in RATE_KEYS) and "tiers" not in cleaned:
        raise PricingError(f"{where} 至少要写一个单价字段或 tiers")
    return cleaned


def validate_pricing(pricing: Any) -> dict[str, dict[str, Any]]:
    """校验并规范化 `pricing:` 段；返回可以原样写进 YAML 的干净副本。

    严格到「多写一个不认识的字段就拒绝」：这些字段是钱的算法，宁可让人把字段名
    改对，也不要写进去后静默不生效（读侧宽容，写侧必须苛刻）。
    """
    if pricing is None:
        return {}
    if not isinstance(pricing, dict):
        raise PricingError("pricing 必须是「provider/model → 单价」的映射")

    cleaned: dict[str, dict[str, Any]] = {}
    for key, item in pricing.items():
        name = str(key).strip()
        if _MODEL_KEY_RE.match(name) is None:
            raise PricingError(
                f"型号键 {key!r} 不合法：必须是 provider/model（例如 zhipu/glm-4.7，不能带空格）"
            )
        if name in cleaned:
            raise PricingError(f"型号 {name} 重复了")
        cleaned[name] = _clean_row(name, item)
    return cleaned


def requires_tier_version(pricing: dict[str, dict[str, Any]]) -> bool:
    """这份价目表里有没有档位规则（有就必须写 tier_version，否则历史账复现不出来）。"""
    return any(row.get("tiers") or row.get("peak") for row in pricing.values())


def check_version(version: Any, *, where: str = "pricing_version") -> str:
    """版本号只允许「看得懂又能排序」的形状：字母数字与 `. + _ -`。"""
    text = str(version or "").strip()
    if not text:
        raise PricingError(f"{where} 不能为空：改了价就必须换版本号，历史账才对得上")
    if len(text) > 64:
        raise PricingError(f"{where} 太长（最多 64 字符）：{text}")
    if re.fullmatch(r"[A-Za-z0-9._+-]+", text) is None:
        raise PricingError(
            f"{where} 只能用字母、数字与 . + _ -（不要空格与中文）：{text!r}"
        )
    return text

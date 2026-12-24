"""契约测试：价目表的写侧校验（`kernel/pricing.py`）。

价钱是**写进 YAML、读时才合并**的配置，写错了不会立刻报错，只会让之后的每一笔
调用记成 NULL 或按错数记账。所以写侧必须苛刻：形状不对就拒绝，且消息要能直接
贴到界面上告诉人「哪个字段错了」。
"""

from __future__ import annotations

import pytest

from portico.kernel.pricing import (
    PricingError,
    check_version,
    requires_tier_version,
    validate_pricing,
)


def test_validate_keeps_known_fields_and_drops_nothing_else() -> None:
    cleaned = validate_pricing(
        {
            "zhipu/glm-4.7": {
                "input": 2.0,
                "output": 8,
                "cached_read": 0.4,
                "source": "  官方挂牌价 ",
                "tiers": [{"when": {"input_gte": 32768}, "output": 16.0}],
                "peak": {
                    "factor": 2,
                    "timezone": "Asia/Shanghai",
                    "windows": ["9:00-12:00"],
                    "weekdays": [5, 1],
                },
            }
        }
    )
    row = cleaned["zhipu/glm-4.7"]
    assert row["input"] == 2.0
    assert row["output"] == 8.0  # int → float，YAML 里写 8 也能认
    assert row["source"] == "官方挂牌价"
    assert row["tiers"] == [{"when": {"input_gte": 32768}, "output": 16.0}]
    peak = row["peak"]
    assert peak["factor"] == 2.0
    # 时刻规范化成两位、星期排序去重、缺省节假日补空
    assert peak["windows"] == ["09:00-12:00"]
    assert peak["weekdays"] == [1, 5]
    assert peak["holidays"] == []


def test_validate_is_pure_and_repeatable() -> None:
    """校验不能就地改用户的输入：界面还要拿原对象算 diff。"""
    payload = {"fake/x": {"input": 1.0, "peak": {"factor": 2.0, "windows": ["09:00-10:00"]}}}
    snapshot = {
        "fake/x": {"input": 1.0, "peak": {"factor": 2.0, "windows": ["09:00-10:00"]}}
    }
    validate_pricing(payload)
    assert payload == snapshot


def test_validate_accepts_empty_and_none() -> None:
    assert validate_pricing(None) == {}
    assert validate_pricing({}) == {}


def test_validate_rejects_zero_rates_row() -> None:
    """整行 0 是合法的（官方免费）；但「一个单价都没写」不是——那是漏写。"""
    assert validate_pricing({"fake/free": {"input": 0.0, "output": 0.0}})["fake/free"]
    with pytest.raises(PricingError, match="至少要写"):
        validate_pricing({"fake/empty": {}})


@pytest.mark.parametrize(
    "key",
    ["nofslash", "a/b/c", "fa ke/x", "fake/ x"],
)
def test_validate_rejects_bad_keys(key: str) -> None:
    with pytest.raises(PricingError, match="provider/model"):
        validate_pricing({key: {"input": 1.0}})


def test_validate_trims_outer_spaces_on_keys() -> None:
    """手写 YAML 时键两边多打空格是常事：去掉外层空格（查找才不会落空）。"""
    assert validate_pricing({" fake/x ": {"input": 1.0}}) == {"fake/x": {"input": 1.0}}


def test_validate_rejects_duplicate_after_strip() -> None:
    """`fake/x` 与 ` fake/x ` 是同一个型号：静默去重会丢掉一半定价。"""
    with pytest.raises(PricingError, match="重复"):
        validate_pricing({"fake/x": {"input": 1.0}, " fake/x ": {"input": 2.0}})


@pytest.mark.parametrize(
    "value, message",
    [
        (-0.1, "负数"),
        (float("inf"), "有限"),
        (float("nan"), "有限"),
        (True, "数字"),
        ("1.0", "数字"),
    ],
)
def test_validate_rejects_bad_rate_values(value: object, message: str) -> None:
    with pytest.raises(PricingError, match=message):
        validate_pricing({"fake/x": {"input": value}})


def test_validate_rejects_unknown_keys_at_every_level() -> None:
    """三层结构里任何一层写错字段名都要报出来（否则静默不生效）。"""
    with pytest.raises(PricingError, match="不认识的字段"):
        validate_pricing({"fake/x": {"inptu": 1.0}})
    with pytest.raises(PricingError, match="when 只认"):
        validate_pricing({"fake/x": {"input": 1.0, "tiers": [{"when": {"input_gt": 1}}]}})
    with pytest.raises(PricingError, match="不认识的字段"):
        validate_pricing(
            {"fake/x": {"input": 1.0, "peak": {"factor": 2, "windows": ["09:00-10:00"], "x": 1}}}
        )


def test_validate_rejects_tier_without_rates() -> None:
    with pytest.raises(PricingError, match="至少要写一个单价字段"):
        validate_pricing({"fake/x": {"input": 1.0, "tiers": [{"when": {"input_gte": 1}}]}})


def test_validate_rejects_empty_tiers_list() -> None:
    """空列表既不是「没有档」也不是「有档」：让人删掉这个键。"""
    with pytest.raises(PricingError, match="空列表"):
        validate_pricing({"fake/x": {"input": 1.0, "tiers": []}})


@pytest.mark.parametrize(
    "windows, message",
    [
        (["09:00"], "HH:MM"),
        (["09:00-09:00"], "终点必须晚于起点"),
        (["25:00-26:00"], "不是合法时刻"),
        ([], "至少给一个时段"),
    ],
)
def test_validate_rejects_bad_peak_windows(windows: list, message: str) -> None:
    with pytest.raises(PricingError, match=message):
        validate_pricing(
            {"fake/x": {"input": 1.0, "peak": {"factor": 1.5, "windows": windows}}}
        )


@pytest.mark.parametrize("holiday", ["2026-13-01", "20261201", "Dec 1"])
def test_validate_rejects_bad_holidays(holiday: str) -> None:
    with pytest.raises(PricingError, match="YYYY-MM-DD|日期"):
        validate_pricing(
            {
                "fake/x": {
                    "input": 1.0,
                    "peak": {"factor": 1.5, "windows": ["09:00-10:00"], "holidays": [holiday]},
                }
            }
        )


def test_validate_allows_explicit_null_peak() -> None:
    """界面把 peak 清空时会传 null：等于「这个型号没有分时档」。"""
    cleaned = validate_pricing({"fake/x": {"input": 1.0, "peak": None}})
    assert cleaned["fake/x"]["peak"] is None


def test_requires_tier_version_only_when_rules_exist() -> None:
    assert requires_tier_version(validate_pricing({"fake/x": {"input": 1.0}})) is False
    assert (
        requires_tier_version(
            validate_pricing({"fake/x": {"input": 1.0, "tiers": [{"input": 2.0}]}})
        )
        is True
    )
    assert (
        requires_tier_version(
            validate_pricing(
                {"fake/x": {"input": 1.0, "peak": {"factor": 2.0, "windows": ["09:00-10:00"]}}}
            )
        )
        is True
    )


@pytest.mark.parametrize("version", ["2026-12-25", "2026-12-25+tier.2", "v1", "2026.12.25"])
def test_check_version_accepts_sortable_shapes(version: str) -> None:
    assert check_version(version) == version


@pytest.mark.parametrize(
    "version, message",
    [
        ("", "不能为空"),
        ("   ", "不能为空"),
        ("2026 12 25", "只能用字母"),
        ("春节价", "只能用字母"),
        ("x" * 80, "太长"),
    ],
)
def test_check_version_rejects_unsortable_shapes(version: str, message: str) -> None:
    with pytest.raises(PricingError, match=message):
        check_version(version)

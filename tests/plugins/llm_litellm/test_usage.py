"""usage 归一：缓存写入按 TTL 拆两档（Kimi / Anthropic 分开回报）。"""

from __future__ import annotations

from typing import Any

from portico_llm_litellm import _cache_write_ttl_split, usage_from_dict


def test_usage_without_cache_ttl_keeps_single_bucket() -> None:
    """厂商回报里没有 TTL 明细：两档为 0，整笔仍走 cache_write_tokens。"""
    usage = usage_from_dict(
        {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "cache_creation_input_tokens": 40,
        }
    )
    assert usage.cache_write_tokens == 40
    assert usage.cache_write_5m_tokens == 0
    assert usage.cache_write_1h_tokens == 0


def test_usage_reads_anthropic_cache_creation() -> None:
    """Anthropic 在 usage 顶层给 cache_creation.ephemeral_5m/1h_input_tokens。"""
    usage = usage_from_dict(
        {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "cache_creation_input_tokens": 40,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 30,
                "ephemeral_1h_input_tokens": 10,
            },
        }
    )
    assert usage.cache_write_tokens == 40
    assert usage.cache_write_5m_tokens == 30
    assert usage.cache_write_1h_tokens == 10


def test_usage_reads_litellm_normalized_details() -> None:
    """LiteLLM 归一化后的位置（prompt_tokens_details）也认。"""
    usage = usage_from_dict(
        {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "cache_creation_input_tokens": 40,
            "prompt_tokens_details": {
                "cached_tokens": 20,
                "cache_creation_token_details": {
                    "ephemeral_5m_input_tokens": 5,
                    "ephemeral_1h_input_tokens": 35,
                },
            },
        }
    )
    assert usage.cached_tokens == 20
    assert usage.cache_write_5m_tokens == 5
    assert usage.cache_write_1h_tokens == 35


def test_ttl_split_prefers_top_level_when_both_present() -> None:
    """两处都有时以 Anthropic 原始字段为准（归一化字段可能是四舍五入过的）。"""
    five, hour = _cache_write_ttl_split(
        {"cache_creation": {"ephemeral_5m_input_tokens": 1, "ephemeral_1h_input_tokens": 2}},
        {"cache_creation_token_details": {"ephemeral_5m_input_tokens": 9, "ephemeral_1h_input_tokens": 9}},
    )
    assert (five, hour) == (1, 2)


def test_ttl_split_ignores_malformed_payloads() -> None:
    cases: list[tuple[dict[str, Any], dict[str, Any]]] = [
        ({}, {}),
        ({"cache_creation": None}, {}),
        ({"cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}}, {}),
        ({"cache_creation": "nope"}, {"cache_creation_token_details": ["nope"]}),
    ]
    for data, details in cases:
        assert _cache_write_ttl_split(data, details) == (0, 0)

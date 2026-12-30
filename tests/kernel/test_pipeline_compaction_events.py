"""契约测试：压缩事务事件（context.compaction.start / end）。

压缩中间会打上游（摘要），可能失败或被取消。用一对事件把它夹住，
`start` 没有配对的 `end` 就说明压缩崩在中间——这是最便宜的可审计性：
不需要新表，也不需要重启对账，事件流里能直接看出来。
"""

from __future__ import annotations

import pytest
from helpers import make_request

from portico.kernel.compaction import CompactionResult
from portico.kernel.harness import PluginHarness
from portico.kernel.types import Deployment, ModelCaps


class _StubCompactor:
    """最小压缩能力：要么按给定的结果返回，要么抛错。"""

    def __init__(self, *, error: Exception | None = None, compacted: bool = True) -> None:
        self.error = error
        self.compacted = compacted

    async def compact(self, req, **_kwargs) -> CompactionResult:
        if self.error is not None:
            raise self.error
        return CompactionResult(
            request=req,
            kept_items=3,
            estimated_tokens_before=1000,
            estimated_tokens_after=600,
            context_window=1000,
            context_window_source="caps",
            trigger="pressure",
            dropped=[{"action": "drop", "index": 0}] if self.compacted else [],
        )


async def _boot(tmp_path):
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    return harness


def _deployment() -> Deployment:
    return Deployment(
        provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
    )


async def _run(harness, compactor) -> CompactionResult | None:
    harness.kernel.capabilities.provide("context_compactor", "test.compactor", compactor)
    return await harness.kernel.pipeline._compact(  # noqa: SLF001 - 只测这一段的留痕
        make_request(), _deployment(), trigger="pressure"
    )


async def test_compact_publishes_start_and_end(tmp_path):
    """压成功：start → end(ok)，end 带够判断「压了多久、压到多少」的字段。"""
    harness = await _boot(tmp_path)
    try:
        seen: list[tuple[str, dict]] = []
        harness.kernel.events.subscribe(
            "context.compaction.start", lambda name, payload: seen.append((name, payload))
        )
        harness.kernel.events.subscribe(
            "context.compaction.end", lambda name, payload: seen.append((name, payload))
        )

        result = await _run(harness, _StubCompactor())

        assert result is not None and result.compacted
        assert [name for name, _ in seen] == [
            "context.compaction.start",
            "context.compaction.end",
        ]
        start = seen[0][1]
        assert start["trigger"] == "pressure"
        assert start["previous"] is False
        end = seen[1][1]
        assert end["status"] == "ok"
        assert end["compacted"] is True
        assert end["dropped_count"] == 1
        assert end["estimated_tokens_before"] == 1000
        assert end["estimated_tokens_after"] == 600
        assert end["duration_ms"] >= 0
    finally:
        await harness.stop()


async def test_compact_reports_skipped_when_nothing_dropped(tmp_path):
    """插件认为不用压：start → end(skipped)，不假装压过。"""
    harness = await _boot(tmp_path)
    try:
        seen: list[tuple[str, dict]] = []
        harness.kernel.events.subscribe(
            "context.compaction.end", lambda name, payload: seen.append((name, payload))
        )

        await _run(harness, _StubCompactor(compacted=False))

        assert seen[-1][1]["status"] == "skipped"
        assert seen[-1][1]["compacted"] is False
    finally:
        await harness.stop()


async def test_compact_failure_still_publishes_end(tmp_path):
    """压缩抛错：end(status=failed) 要落下来，原始异常照旧抛给调用方。"""
    harness = await _boot(tmp_path)
    try:
        seen: list[tuple[str, dict]] = []
        harness.kernel.events.subscribe(
            "context.compaction.start", lambda name, payload: seen.append((name, payload))
        )
        harness.kernel.events.subscribe(
            "context.compaction.end", lambda name, payload: seen.append((name, payload))
        )

        with pytest.raises(RuntimeError):
            await _run(harness, _StubCompactor(error=RuntimeError("摘要上游 500")))

        assert [name for name, _ in seen] == [
            "context.compaction.start",
            "context.compaction.end",
        ]
        end = seen[1][1]
        assert end["status"] == "failed"
        assert "摘要上游 500" in end["error"]
    finally:
        await harness.stop()


async def test_compacted_event_carries_checkpoint_text(tmp_path):
    """压缩后模型到底看到了什么：`context.compacted` 里带一份 checkpoint 全文。"""
    harness = await _boot(tmp_path)
    try:
        seen: list[dict] = []
        harness.kernel.events.subscribe(
            "context.compacted", lambda name, payload: seen.append(payload)
        )
        req = make_request()
        checkpoint = "<compacted-summary>\n摘要\n</compacted-summary>\n<decision-ledger>\n…\n</decision-ledger>"
        result = CompactionResult(
            request=req,
            dropped=[{"action": "drop", "index": 0}],
            kept_items=3,
            estimated_tokens_before=1000,
            estimated_tokens_after=600,
            context_window=1000,
            context_window_source="caps",
            trigger="pressure",
            checkpoint_text=checkpoint,
        )

        await harness.kernel.pipeline._publish_compaction(req, result)  # noqa: SLF001

        assert seen[0]["checkpoint_text"] == checkpoint
    finally:
        await harness.stop()


async def test_compacted_event_omits_checkpoint_when_absent(tmp_path):
    """旧插件不返回 checkpoint 时不塞空字段（事件流别多一个 null）。"""
    harness = await _boot(tmp_path)
    try:
        seen: list[dict] = []
        harness.kernel.events.subscribe(
            "context.compacted", lambda name, payload: seen.append(payload)
        )
        req = make_request()
        result = CompactionResult(
            request=req,
            dropped=[{"action": "drop", "index": 0}],
            kept_items=3,
            context_window=1000,
            trigger="pressure",
        )

        await harness.kernel.pipeline._publish_compaction(req, result)  # noqa: SLF001

        assert "checkpoint_text" not in seen[0]
    finally:
        await harness.stop()

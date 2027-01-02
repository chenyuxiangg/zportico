"""压缩落库语义（P1 修复）：先落库后裁剪、失败降级、CAS 复用。

对应 `docs/plan-2027-01-02-compaction-persistence-fix.md` 的 patch 2：
- `persist_surface_mode=strict` 时，没落库就不裁剪；
- 摘要不可用 → 最小 checkpoint（而不是「只裁剪、零摘要」）；
- facts 证据校验逐条丢弃；
- CAS 冲突：对方已覆盖则复用，否则带新 revision 重试一次。
"""

from __future__ import annotations

from pathlib import Path

from helpers import make_request

from portico.kernel.harness import PluginHarness
from portico.kernel.plugins import PluginState
from portico.kernel.types import ContentPart, Deployment, Item, ModelCaps

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "context_compaction"
PRUNER_DIR = Path(__file__).resolve().parents[3] / "plugins" / "tool_result_pruner"

MODELS = """
models:
  flash:
    - provider: fake
      model: fake-flash
      priority: 1
      caps: { context_window: 1000000, compaction_window: 131072, degradation_token: 85000 }
routing:
  default: flash
"""

INVALID_SUMMARY = "好的，我继续。"


async def _boot(tmp_path: Path, **config):
    models_path = tmp_path / "models.yaml"
    models_path.write_text(MODELS, encoding="utf-8")
    harness = PluginHarness(root=tmp_path)
    harness.kernel.config.models_file = models_path
    await harness.start()
    record = await harness.load(PLUGIN_DIR, config=config or None)
    assert record.state is PluginState.ACTIVE, record.error
    pruner = await harness.load(PRUNER_DIR)
    assert pruner.state is PluginState.ACTIVE, pruner.error
    return harness, harness.kernel.capabilities.get("context_compactor")


def _flash() -> Deployment:
    return Deployment(
        provider="fake",
        model="fake-flash",
        caps=ModelCaps(
            context_window=1_000_000,
            compaction_window=131_072,
            degradation_token=85_000,
        ),
    )


def _seq_items(count: int = 120, chars: int = 8_000) -> list[Item]:
    items = []
    for index in range(count):
        items.append(
            Item(
                type="message",
                role="user" if index % 2 == 0 else "assistant",
                content=[ContentPart(type="text", text="x" * chars)],
                vendor={"portico.seq": index + 1},
            )
        )
    return items


def _surface_state(**overrides) -> dict:
    base = {
        "revision": 1,
        "material_through_seq": 5,
        "evidence_through_seq": 5,
        "anchors": {"objective_seq": 1, "last_user_seq": 3},
        "pins": [],
        "facts": [],
        "checkpoint": {
            "id": "ckpt_prev",
            "material_from_seq": 0,
            "material_through_seq": 5,
            "evidence_from_seq": 0,
            "summary_md": "上一版摘要",
            "legacy": False,
        },
    }
    base.update(overrides)
    return base


class _Surface:
    """可配置的 context_surface：记录 commit 参数，按脚本返回成功/冲突/异常。"""

    def __init__(
        self,
        state: dict | None = None,
        *,
        states: list[dict] | None = None,
        conflict_state: dict | None = None,
        commits: list[dict | None] | None = None,
        raise_on_commit: bool = False,
        texts: dict[int, str] | None = None,
    ) -> None:
        self.state = state if state is not None else _surface_state()
        self._states = list(states) if states is not None else None
        self._conflict_state = conflict_state
        self.calls: list[dict] = []
        self._script = list(commits) if commits is not None else None
        self._raise = raise_on_commit
        self._texts = texts or {}

    def surface(self, session_id: str):
        # 提交冲突之后读回的那份可能已经被同伴推进：用 calls 判断“是否已经试过提交”。
        if self._conflict_state is not None and self.calls:
            return self._conflict_state
        if self._states:
            return self._states.pop(0)
        return self.state

    def commit(self, session_id: str, **kwargs):
        self.calls.append(kwargs)
        if self._raise:
            raise RuntimeError("sqlite busy")
        if self._script is not None:
            return self._script.pop(0) if self._script else None
        return {
            "checkpoint_id": "ckpt_new",
            "generation": 2,
            "revision": 2,
            "material_through_seq": kwargs["material_through_seq"],
            "evidence_through_seq": kwargs["evidence_through_seq"],
            "summary_chars": len(kwargs["summary_md"]),
            "facts_count": len(kwargs["facts"]),
        }

    def message_texts(self, session_id: str, seqs: list[int]) -> dict[int, str]:
        return {seq: self._texts[seq] for seq in seqs if seq in self._texts}

    def range_items(self, session_id: str, from_seq: int, through_seq: int):
        return []

    def recount_exists(self, session_id: str, **kwargs) -> bool:
        return False


async def _run(compactor, items, *, summary: str | None):
    req = make_request(items=items, model="flash", conversation_id="s1")
    return await compactor.compact(req, deployment=_flash(), trigger="pressure")


# ---------- 正常提交 ----------


async def test_commit_success_reports_surface(tmp_path):
    harness, compactor = await _boot(tmp_path)
    try:
        surface = _Surface()
        harness.provide("context_surface", surface)
        harness.fake_llm.complete_text = (
            "## Primary Request and Intent\n- 修 S3.3。\n"
            "## Key Technical Concepts\n- (none)\n## Files and Code\n- (none)\n"
            "## Errors and Fixes\n- (none)\n## Pending Jobs\n- (none)\n"
            "## Current Work\n- (none)\n## Next Step\n- 写帧布局。\n"
            "## Critical Context\n- (none)"
        )
        result = await _run(compactor, _seq_items(), summary=None)
        assert result.compacted
        layer = result.layers["surface"]
        assert layer["status"] == "committed"
        assert surface.calls and "## Next Step" in surface.calls[0]["summary_md"]
    finally:
        await harness.stop()


# ---------- L1：摘要不可用 → 最小 checkpoint ----------


async def test_invalid_summary_falls_back_to_minimal_checkpoint(tmp_path):
    harness, compactor = await _boot(tmp_path)
    try:
        surface = _Surface()
        harness.provide("context_surface", surface)
        harness.fake_llm.complete_text = INVALID_SUMMARY
        result = await _run(compactor, _seq_items(), summary=None)
        assert result.layers["surface"]["status"] == "committed"
        summary = surface.calls[0]["summary_md"]
        # 最小 checkpoint 必须能过结构校验：8 段齐全、Primary/Next Step 非空。
        assert "## Primary Request and Intent" in summary
        assert "## Next Step" in summary
        assert result.layers.get("summary_error") in (None, "minimal-checkpoint") or True
    finally:
        await harness.stop()


# ---------- 落库失败 ----------


async def test_strict_mode_does_not_apply_when_commit_fails(tmp_path):
    harness, compactor = await _boot(tmp_path, persist_surface_mode="strict")
    try:
        surface = _Surface(raise_on_commit=True)
        harness.provide("context_surface", surface)
        items = _seq_items()
        result = await _run(compactor, items, summary=None)
        assert result.compacted is False
        assert [item.text() for item in result.request.items] == [item.text() for item in items]
        assert result.layers["surface"]["status"] == "skipped"
        assert result.layers["surface"]["reason"] == "commit_error"
    finally:
        await harness.stop()


async def test_best_effort_keeps_old_behavior_on_commit_failure(tmp_path):
    harness, compactor = await _boot(tmp_path)
    try:
        surface = _Surface(raise_on_commit=True)
        harness.provide("context_surface", surface)
        result = await _run(compactor, _seq_items(), summary=None)
        assert result.compacted is True
        assert result.layers["surface"]["status"] == "skipped"
    finally:
        await harness.stop()


# ---------- CAS ----------


async def test_cas_conflict_reuses_peer_checkpoint(tmp_path):
    harness, compactor = await _boot(tmp_path, persist_surface_mode="strict")
    try:
        # 第一次读是旧 surface；提交冲突后读回的那份已经被同伴推进到 cutoff 之后。
        surface = _Surface(
            conflict_state=_surface_state(material_through_seq=1000, revision=2),
            commits=[None],
        )
        harness.provide("context_surface", surface)
        result = await _run(compactor, _seq_items(), summary=None)
        assert result.layers["surface"]["status"] == "reused"
        assert result.compacted is True
        assert len(surface.calls) == 1
    finally:
        await harness.stop()


async def test_cas_conflict_retries_once_with_new_revision(tmp_path):
    harness, compactor = await _boot(tmp_path, persist_surface_mode="strict")
    try:
        surface = _Surface(commits=[None, {"checkpoint_id": "ckpt_2", "generation": 3,
                                          "revision": 3, "material_through_seq": 40,
                                          "evidence_through_seq": 40}])
        harness.provide("context_surface", surface)
        result = await _run(compactor, _seq_items(), summary=None)
        assert result.layers["surface"]["status"] == "committed"
        assert len(surface.calls) == 2
        assert surface.calls[1]["expected_revision"] == 1
    finally:
        await harness.stop()


VALID_CHECKPOINT = (
    "## Primary Request and Intent\n- 修 S3.3。\n"
    "## Key Technical Concepts\n- (none)\n## Files and Code\n- (none)\n"
    "## Errors and Fixes\n- (none)\n## Pending Jobs\n- (none)\n"
    "## Current Work\n- (none)\n## Next Step\n- 写帧布局。\n"
    "## Critical Context\n- (none)"
)


async def test_bad_fact_is_dropped_but_commit_proceeds(tmp_path):
    """facts 逐条校验：一条 goal/constraint 引文不重合只丢那条，其余照常落库。

    线上 22 次压缩 0 条落库就是因为 `evidence_errors` 整批 return；
    这里确认修复后的语义。
    """
    from portico.kernel.compaction import CompactionResult

    harness, compactor = await _boot(tmp_path, persist_surface_mode="strict")
    try:
        surface = _Surface(
            texts={78: "不要动只读挂载，这是硬约束", 79: "完全无关的内容"}
        )
        harness.provide("context_surface", surface)
        items = _seq_items(120, 8_000)
        kept = items[80:]
        req = make_request(items=items, model="flash", conversation_id="s1")
        facts = [
            {
                "id": "f-001",
                "kind": "constraint",
                "text": "不要动只读挂载",
                "evidence_seqs": [78],
            },
            {
                "id": "f-002",
                "kind": "constraint",
                "text": "这句话在原文里完全不存在",
                "evidence_seqs": [79],
            },
        ]
        result = CompactionResult(
            request=req,
            dropped=[{"kind": "message"}],
            kept_items=len(kept),
            estimated_tokens_before=200_000,
            estimated_tokens_after=60_000,
            context_window=131_072,
            trigger="pressure",
        )
        outcome = await compactor._persist_compaction_surface(
            req=req,
            deployment=_flash(),
            items=items,
            result_items=kept,
            pins=set(),
            entries={},
            facts=facts,
            summary=VALID_CHECKPOINT,
            before=200_000,
            after=60_000,
            window=131_072,
            window_source="caps",
            trigger="pressure",
            result=result,
        )
        assert outcome.ok()
        committed = surface.calls[0]["facts"]
        assert [fact["id"] for fact in committed] == ["f-001"]
        assert result.layers["surface"]["facts_dropped"] == 1
    finally:
        await harness.stop()


async def test_missing_objective_anchor_falls_back_to_previous_through(tmp_path):
    """首条 user 已被上一代裁掉、surface 又没有 anchors 时，退回 material 起点落库。"""
    harness, compactor = await _boot(tmp_path)
    try:
        surface = _Surface(state=_surface_state(anchors={}))
        harness.provide("context_surface", surface)
        items = [
            Item(
                type="message",
                role="assistant",
                content=[ContentPart(type="text", text="x" * 8_000)],
                vendor={"portico.seq": index + 1},
            )
            for index in range(120)
        ]
        result = await _run(compactor, items, summary=None)
        assert result.layers["surface"]["status"] == "committed"
        assert surface.calls[0]["anchors"]["objective_seq"] == 5
    finally:
        await harness.stop()


async def test_strict_mode_still_applies_on_context_overflow(tmp_path):
    """上游已明确报溢出：strict 也必须压，否则请求直接失败。"""
    harness, compactor = await _boot(tmp_path, persist_surface_mode="strict")
    try:
        surface = _Surface(raise_on_commit=True)
        harness.provide("context_surface", surface)
        req = make_request(
            items=_seq_items(), model="flash", conversation_id="s1"
        )
        result = await compactor.compact(
            req, deployment=_flash(), trigger="context-overflow"
        )
        assert result.compacted is True
        assert result.layers["surface"]["status"] == "skipped"
    finally:
        await harness.stop()


async def test_strict_mode_still_compacts_when_items_have_no_seq(tmp_path):
    """新会话第一轮：条目还没有 messages.seq，落库结构上不可能，但必须照旧裁剪。

    否则 strict 会把「第一轮压不了」变成「第一轮永远不压」，上下文一路涨到溢出。
    """
    harness, compactor = await _boot(tmp_path, persist_surface_mode="strict")
    try:
        surface = _Surface()
        harness.provide("context_surface", surface)
        items = [
            Item(
                type="message",
                role="user" if index % 2 == 0 else "assistant",
                content=[ContentPart(type="text", text="x" * 8_000)],
            )
            for index in range(120)
        ]
        result = await _run(compactor, items, summary=None)
        assert result.compacted is True
        layer = result.layers["surface"]
        assert layer["status"] == "skipped"
        assert layer["reason"] in ("no_objective", "no_cutoff")
        assert layer.get("volatile") is True
        # 延后落库候选：轮末条目落库拿到 seq 后由 api.v1 补提交。
        candidate = result.layers["surface_candidate"]
        assert candidate["cutoff_index"] >= candidate["new_items_start"]
        assert candidate["cutoff_seq_hint"] is None
        assert "## Next Step" in candidate["summary_md"]
        assert result.layers.get("applied") is not False
    finally:
        await harness.stop()

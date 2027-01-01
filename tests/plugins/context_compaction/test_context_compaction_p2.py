"""P2：D 归一阈值、anchored 校准、facts 转正、分段预算与 summary 原料。"""

from __future__ import annotations

from pathlib import Path

from helpers import make_request

from portico.kernel.context_surface import merge_facts, validate_evidence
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
  smart:
    - { provider: fake, model: fake-model, priority: 1 }
routing:
  default: flash
"""

VALID_SUMMARY = """## Primary Request and Intent
- 修完 .text 差异并提交。
## Key Technical Concepts
- C。
## Files and Code
- event.c
## Errors and Fixes
- (none)
## Pending Jobs
- NOMEM 用例。
## Current Work
- 改映射。
## Next Step
- 跑 test_event.c。
## Critical Context
- 不要动只读挂载。"""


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


def _msg(role: str, text: str) -> Item:
    return Item(type="message", role=role, content=[ContentPart(type="text", text=text)])


def _flash(caps: ModelCaps | None = None) -> Deployment:
    return Deployment(
        provider="fake",
        model="fake-flash",
        caps=caps
        or ModelCaps(
            context_window=1_000_000,
            compaction_window=131_072,
            degradation_token=85_000,
        ),
    )


class _Surface:
    """最小 context_surface 能力：只给上下文，不落库。"""

    def __init__(self, surface: dict, range_items: list | None = None):
        self._surface = surface
        self._range = range_items or []

    def surface(self, session_id: str):
        return self._surface

    def commit(self, session_id: str, **kwargs):
        return None

    def range_items(self, session_id: str, from_seq: int, through_seq: int):
        return [
            item.model_dump(mode="json")
            for item in self._range
            if (seq := item.vendor.get("portico.seq")) is not None
            and from_seq < int(seq) <= through_seq
        ]

    def recount_exists(self, session_id: str, **kwargs) -> bool:
        return False


def _surface(**overrides) -> dict:
    base = {
        "revision": 1,
        "material_through_seq": 10,
        "evidence_through_seq": 10,
        "anchors": {"objective_seq": 1, "last_user_seq": 9},
        "pins": [],
        "facts": [],
        "last_observed_tokens": 80_000,
        "last_estimate_tokens": 50_000,
        "observed_at_seq": 10,
        "model": "fake/fake-flash",
        "checkpoint": {
            "id": "ckpt_1",
            "material_from_seq": 0,
            "material_through_seq": 10,
            "evidence_from_seq": 0,
            "summary_md": "上一版摘要",
            "legacy": False,
        },
    }
    base.update(overrides)
    return base


def _heavy_items(messages: int = 120, chars: int = 4_000) -> list[Item]:
    return [_msg("user" if index % 2 == 0 else "assistant", "x" * chars) for index in range(messages)]


# ---------- D 归一 ----------


async def test_flash_uses_degradation_point_and_target_clamp(tmp_path):
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = VALID_SUMMARY
        req = make_request(items=_heavy_items(), model="flash", conversation_id="s1")
        result = await compactor.compact(req, deployment=_flash(), trigger="pressure")
        layers = result.layers
        assert layers["degradation_token"] == 85_000
        assert layers["degradation_source"] == "caps"
        assert layers["trigger_tokens"] == 85_000
        assert layers["target_tokens"] <= int(85_000 * 0.5)
        assert layers["target_tokens"] >= layers["fixed_tokens"] + 8_000
        assert layers["calibration"] == "estimate"
        assert result.compacted
        assert result.estimated_tokens_after <= layers["target_tokens"]
    finally:
        await harness.stop()


async def test_window_fallback_line_uses_min_of_d_and_75_percent(tmp_path):
    """T2：窗口的 75% 比 D 小时，先按窗口线触发。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = VALID_SUMMARY
        caps = ModelCaps(
            context_window=100_000, compaction_window=100_000, degradation_token=120_000
        )
        req = make_request(items=_heavy_items(messages=80), model="flash", conversation_id="s1")
        result = await compactor.compact(
            req,
            deployment=Deployment(provider="fake", model="fake-flash", caps=caps),
            trigger="pressure",
        )
        assert result.layers["trigger_tokens"] == 75_000
        assert result.compacted
    finally:
        await harness.stop()


async def test_same_turn_below_trigger_reuses_checkpoint(tmp_path):
    harness, compactor = await _boot(tmp_path)
    try:
        req = make_request(items=[_msg("user", "x" * 30_000)], model="flash")
        result = await compactor.compact(
            req, deployment=_flash(), trigger="pressure", observed_tokens=80_000
        )
        assert result.compacted is False
        assert result.request is req
    finally:
        await harness.stop()


async def test_anchored_calibration_uses_observed_plus_delta(tmp_path):
    harness, compactor = await _boot(tmp_path)
    try:
        harness.provide("context_surface", _Surface(_surface()))
        harness.fake_llm.complete_text = VALID_SUMMARY
        # 本轮估算 60k，上一轮估算 50k ⇒ calibrated = 80k + 10k = 90k ≥ 85k。
        req = make_request(
            items=[_msg("user", "x" * 240_000)], model="flash", conversation_id="s1"
        )
        result = await compactor.compact(
            req, deployment=_flash(), trigger="pressure", observed_tokens=80_000
        )
        assert result.layers["calibration"] == "anchored"
        assert result.layers["calibrated_tokens"] == 90_000
        assert result.compacted
    finally:
        await harness.stop()


async def test_stale_observation_falls_back_to_estimate(tmp_path):
    """observed 对应的前缀已经被压走：不能做 observed + delta。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.provide(
            "context_surface",
            _Surface(_surface(material_through_seq=20, observed_at_seq=10)),
        )
        req = make_request(items=[_msg("user", "x" * 320_000)], model="flash", conversation_id="s1")
        result = await compactor.compact(
            req, deployment=_flash(), trigger="pressure", observed_tokens=80_000
        )
        assert result.layers["calibration"] == "estimate"
        assert result.layers["calibrated_tokens"] == int(80_000 * 1.1)
        assert result.compacted
    finally:
        await harness.stop()


# ---------- facts ----------


def test_merge_facts_keeps_goal_constraint_and_latest_next_step():
    previous = [
        {"kind": "goal", "text": "旧目标", "status": "active"},
        {"kind": "constraint", "text": "不要动 /opt", "status": "active"},
        {"kind": "next_step", "text": "旧下一步"},
        {"kind": "file", "text": "a.py"},
    ]
    incoming = [
        {"kind": "goal", "text": "新目标", "status": "active"},
        {"kind": "constraint", "text": "不要动 /opt", "status": "active"},
        {"kind": "next_step", "text": "新下一步"},
        {"kind": "file", "text": "a.py"},
    ]
    merged = merge_facts(previous, incoming)
    goals = [fact for fact in merged if fact["kind"] == "goal"]
    assert {fact["text"] for fact in goals} == {"旧目标", "新目标"}
    assert any(fact.get("status") == "已过期" for fact in goals)
    assert len([fact for fact in merged if fact["kind"] == "constraint"]) == 1
    assert [fact["text"] for fact in merged if fact["kind"] == "next_step"] == ["新下一步"]
    assert len([fact for fact in merged if fact["kind"] == "file"]) == 1


def test_merge_facts_enforces_item_and_char_budget():
    previous = [
        {"kind": "decision", "text": f"决策 {index} " + "x" * 180} for index in range(20)
    ]
    merged = merge_facts(previous, [], max_items=48, max_chars=6000, fact_max_chars=200)
    assert len(merged) <= 12  # decision 的 kind 上限
    assert sum(len(fact["text"]) for fact in merged) <= 6000


def test_evidence_quote_mismatch_is_rejected():
    facts = [{"id": "f1", "kind": "goal", "text": "用户要求修完差异并提交", "evidence_seqs": [5]}]
    errors = validate_evidence(
        facts, evidence_from=0, evidence_through=10, messages={5: "完全无关的另一句话"}
    )
    assert errors and "不重合" in errors[0]
    ok = validate_evidence(
        facts, evidence_from=0, evidence_through=10, messages={5: "目标：用户要求修完差异并提交"}
    )
    assert ok == []


async def test_summary_material_is_bounded_prior_plus_increment(tmp_path):
    """正常一代只给「上一版摘要 + 增量原文」，不把整段历史重发。"""
    harness, compactor = await _boot(tmp_path)
    try:
        items = []
        for index in range(1, 11):
            item = _msg("user" if index % 2 else "assistant", f"[msg-{index}]")
            item.vendor = {"portico.seq": index}
            items.append(item)
        material = compactor._summary_material(  # noqa: SLF001 - 直接断言原料契约
            items, _surface(material_through_seq=2, observed_at_seq=2), limit=10
        )
        texts = [item.text() for item in material]
        assert "<prior-checkpoint>" in texts[0] and "上一版摘要" in texts[0]
        joined = "\n".join(texts)
        assert "[msg-1]" not in joined and "[msg-2]" not in joined
        assert "[msg-3]" in joined and "[msg-10]" in joined
    finally:
        await harness.stop()


async def test_facts_block_precedes_summary_in_checkpoint(tmp_path):
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = VALID_SUMMARY
        items = [_msg("user", "原始任务：修完 .text 差异" + "x" * 20_000)] + [
            _msg("assistant", "噪音" * 20_000) for _ in range(12)
        ]
        req = make_request(items=items, model="flash", conversation_id="s1")
        result = await compactor.compact(req, deployment=_flash(), trigger="pressure")
        checkpoint = result.request.items[0].text()
        assert checkpoint.index("<facts>") < checkpoint.index("<compacted-summary>")
        assert "goal: 原始任务：修完 .text 差异" in checkpoint
    finally:
        await harness.stop()


async def test_model_facts_are_merged_with_quote_evidence(tmp_path):
    """模型输出的 <facts-json>：constraint/failure 按逐字 quote 解析出 evidence。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = (
            VALID_SUMMARY
            + '\n<facts-json>\n[{"kind":"constraint","text":"不要动 /opt 只读挂载","quote":"不要动 /opt 只读挂载"},'
            '{"kind":"failure","text":"NOMEM 映射错误","quote":"NOMEM 映射错误"}]\n</facts-json>\n'
        )
        items = [
            _msg("user", "原始任务：修完 .text 差异" + "x" * 80_000),
            _msg("assistant", "不要动 /opt 只读挂载" + "x" * 80_000),
            _msg("assistant", "NOMEM 映射错误" + "x" * 80_000),
            _msg("assistant", "噪音" * 80_000),
            *[_msg("assistant", "噪音" * 20_000) for _ in range(8)],
        ]
        for index, item in enumerate(items, start=1):
            item.vendor = {"portico.seq": index}
        req = make_request(items=items, model="flash", conversation_id="s1")
        result = await compactor.compact(req, deployment=_flash(), trigger="pressure")
        checkpoint = result.request.items[0].text()
        assert "<facts-json>" not in checkpoint
        assert "constraint: 不要动 /opt 只读挂载" in checkpoint
        assert "failure: NOMEM 映射错误" in checkpoint
    finally:
        await harness.stop()


async def test_model_can_drop_obsolete_facts_but_not_constraints(tmp_path):
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = (
            VALID_SUMMARY
            + '\n<facts-json>\n[{"kind":"decision","text":"旧决策","action":"drop","reason":"过时"},'
            '{"kind":"constraint","text":"不要动 /opt 只读挂载","action":"drop","reason":"想删"}]\n</facts-json>\n'
        )
        surface = _surface(
            facts=[
                {"kind": "decision", "text": "旧决策", "evidence_seqs": [1]},
                {"kind": "constraint", "text": "不要动 /opt 只读挂载", "evidence_seqs": [1]},
            ]
        )
        harness.provide("context_surface", _Surface(surface))
        items = [
            _msg("user", "原始任务" + "x" * 80_000),
            _msg("assistant", "噪音" * 80_000),
            *[_msg("assistant", "噪音" * 20_000) for _ in range(8)],
        ]
        for index, item in enumerate(items, start=1):
            item.vendor = {"portico.seq": index}
        req = make_request(items=items, model="flash", conversation_id="s1")
        result = await compactor.compact(req, deployment=_flash(), trigger="pressure")
        checkpoint = result.request.items[0].text()
        assert "decision: 旧决策" not in checkpoint
        assert "constraint: 不要动 /opt 只读挂载" in checkpoint
    finally:
        await harness.stop()


async def test_full_recount_uses_original_chunks_and_records_flag(tmp_path):
    """超预算：原文分块 map + reduce，落库带 recount=1。"""
    harness, compactor = await _boot(
        tmp_path, summary_input_budget_tokens=200, summary_chunk_tokens=40_000
    )
    try:
        harness.fake_llm.complete_text = (
            VALID_SUMMARY
            + '\n<facts-json>\n[{"kind":"failure","text":"NOMEM 映射错误",'
            '"quote":"NOMEM 映射错误"} ]\n</facts-json>\n'
        )
        range_items = []
        for index in range(1, 21):
            item = _msg(
                "user" if index % 2 else "assistant",
                ("NOMEM 映射错误" if index == 3 else f"[msg-{index}]") + "x" * 20_000,
            )
            item.vendor = {"portico.seq": index}
            range_items.append(item)
        surface = _surface(
            material_through_seq=2,
            evidence_from_seq=0,
            checkpoint={
                "id": "ckpt_1",
                "material_from_seq": 0,
                "material_through_seq": 2,
                "evidence_from_seq": 0,
                "summary_md": "上一版摘要",
                "legacy": False,
            },
        )
        harness.provide("context_surface", _Surface(surface, range_items))
        req = make_request(items=range_items, model="flash", conversation_id="s1")
        result = await compactor.compact(req, deployment=_flash(), trigger="pressure")
        assert result.layers["summary_mode"] == "recount"
        assert result.layers["recount"]["chunks"] >= 2
        assert result.layers["recount"]["range"]["from"] == 0
        assert 2 < result.layers["recount"]["range"]["through"] <= 20
        assert result.layers["summary_error"] == "recount"
        checkpoint = result.request.items[0].text()
        assert "failure: NOMEM 映射错误" in checkpoint
    finally:
        await harness.stop()


async def test_degrade_forces_compaction_below_trigger(tmp_path):
    """T4：filler≥2 时即使没到 trigger 也强制压到 degrade。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = VALID_SUMMARY
        # 约 60k token：低于 85k 的 trigger，但带了 degrade 强制。
        req = make_request(
            items=[_msg("user", "x" * 240_000)], model="flash", conversation_id="s1"
        )
        result = await compactor.compact(
            req, deployment=_flash(), trigger="pressure", degrade=True
        )
        assert result.compacted is True
        assert result.layers["forced_degrade"] is True
        assert result.layers["target_tokens"] <= result.layers["degrade_tokens"]
        assert result.estimated_tokens_after <= result.layers["target_tokens"]
    finally:
        await harness.stop()


async def test_negative_delta_anchored_corrects_overestimate(tmp_path):
    """上一轮估高了：observed < estimate_prev，负 delta 要能把压力降下来。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.provide(
            "context_surface",
            _Surface(
                _surface(
                    last_observed_tokens=50_000,
                    last_estimate_tokens=90_000,
                    observed_at_seq=10,
                )
            ),
        )
        # 本轮估算 60k；delta = 60k − 90k = −30k，bias = 50k − 90k = −40k，
        # calibrated = 50k − 30k = 20k，远低于 85k 的 trigger。
        req = make_request(
            items=[_msg("user", "x" * 240_000)], model="flash", conversation_id="s1"
        )
        result = await compactor.compact(req, deployment=_flash(), trigger="pressure")
        assert result.compacted is False
        assert result.layers["calibration"] == "anchored"
        assert result.layers["calibration_delta"] == -30_000
        assert result.layers["calibration_bias"] == -40_000
        assert result.layers["calibrated_tokens"] == 20_000
    finally:
        await harness.stop()

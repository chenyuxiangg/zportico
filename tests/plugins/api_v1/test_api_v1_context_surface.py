"""持久上下文视图（P1）：迁移/回填、单事务双写、anchors/pins 重注入、自动压缩落库。"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.storage import migrate
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"
COMPACTOR_DIR = REPO_ROOT / "plugins" / "context_compaction"

sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_store import SessionStore  # noqa: E402

VALID_SUMMARY = """## Primary Request and Intent
- 实现分档价，按 todo 推进。
## Key Technical Concepts
- Python, YAML 价目表。
## Files and Code
- src/portico/kernel/pricing.py
## Errors and Fixes
- (none)
## Pending Jobs
- 选档逻辑。
## Current Work
- 正在写 tiers 解析。
## Next Step
- 落 price_for()。
## Critical Context
- 用户要求先算准再扩展。"""

USER_ITEMS = [
    {"type": "message", "role": "user", "content": [{"type": "text", "text": "hi"}]}
]


class EchoLLM(FakeLLMProvider):
    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(type="text.delta", index=0, text="好的")
        yield StreamEvent(type="usage", usage=Usage(input_tokens=7, output_tokens=3))
        yield StreamEvent(type="end", finish_reason="stop")


@pytest.fixture()
def store(tmp_path: Path) -> SessionStore:
    connection = sqlite3.connect(tmp_path / "surface.db")
    connection.row_factory = sqlite3.Row
    migrate(connection, "api.v1", PLUGIN_DIR / "migrations")
    return SessionStore(connection)


def _fill(store: SessionStore, session_id: str) -> list[int]:
    store.create_session(session_id=session_id, title="t")
    seqs = []
    for role, text in (
        ("user", "原始目标：修完差异并提交"),
        ("assistant", "先看文件"),
        ("user", "继续，别动只读挂载"),
        ("assistant", "好的"),
    ):
        entry = store.add_message(
            session_id=session_id,
            role=role,
            content=[{"type": "text", "text": text}],
        )
        seqs.append(int(entry["seq"]))
    return seqs


def _commit(store: SessionStore, session_id: str, *, cutoff: int, pins=None):
    return store.commit_context_checkpoint(
        session_id,
        summary_md=VALID_SUMMARY,
        facts=[],
        anchors={"objective_seq": 1, "last_user_seq": cutoff},
        pins=pins or [],
        material_from_seq=0,
        material_through_seq=cutoff,
        evidence_from_seq=0,
        evidence_through_seq=cutoff,
        trigger="pressure",
    )


# ---------- 存储/迁移 ----------


def test_commit_is_single_transaction_and_dual_writes_old_fields(store: SessionStore):
    seqs = _fill(store, "s1")
    committed = _commit(store, "s1", cutoff=seqs[2])
    assert committed is not None and committed["revision"] == 1

    surface = store.context_surface("s1")
    assert surface is not None
    assert surface["material_through_seq"] == seqs[2]
    assert surface["checkpoint"]["summary_md"] == VALID_SUMMARY
    # 旧字段双写：回滚到旧代码仍看到当前 cutoff。
    legacy = store.get_compaction("s1")
    assert legacy["through_seq"] == seqs[2]
    assert legacy["summary"] == VALID_SUMMARY
    # UNIQUE(session_id, generation) 与 active 唯一性
    rows = store._conn.execute(
        "SELECT generation, status FROM context_checkpoints WHERE session_id = ?",
        ("s1",),
    ).fetchall()
    assert [(row["generation"], row["status"]) for row in rows] == [(1, "active")]


def test_cas_conflict_rolls_back_without_moving_cutoff(store: SessionStore):
    seqs = _fill(store, "s2")
    first = _commit(store, "s2", cutoff=seqs[0])
    assert first is not None
    stale = store.commit_context_checkpoint(
        "s2",
        summary_md=VALID_SUMMARY.replace("分档价", "旧视图"),
        facts=[],
        anchors={"objective_seq": 1},
        pins=[],
        material_from_seq=0,
        material_through_seq=seqs[3],
        evidence_from_seq=0,
        evidence_through_seq=seqs[3],
        trigger="pressure",
        expected_revision=0,  # 过期 revision
    )
    assert stale is None
    surface = store.context_surface("s2")
    assert surface["revision"] == first["revision"]
    assert surface["material_through_seq"] == seqs[0]
    active = store._conn.execute(
        "SELECT COUNT(*) FROM context_checkpoints WHERE session_id = ? AND status = 'active'",
        ("s2",),
    ).fetchone()[0]
    assert active == 1


def test_legacy_surface_backfills_without_losing_anchors(store: SessionStore):
    seqs = _fill(store, "s3")
    store.set_compaction("s3", summary="旧版摘要", through_seq=seqs[2])
    store._conn.execute("DELETE FROM session_context_state WHERE session_id = 's3'")
    store._conn.execute("DELETE FROM context_checkpoints WHERE session_id = 's3'")
    store._conn.commit()

    surface = store.context_surface("s3")
    assert surface is not None
    assert surface["checkpoint"]["legacy"] is True
    assert surface["checkpoint"]["summary_md"] == "旧版摘要"
    assert surface["anchors"] == {"objective_seq": seqs[0], "last_user_seq": seqs[2]}
    # 回填后旧字段读法保持一致
    assert store.get_compaction("s3")["through_seq"] == seqs[2]


def test_rollback_advancing_old_field_wins_over_stale_new_state(store: SessionStore):
    seqs = _fill(store, "s4")
    _commit(store, "s4", cutoff=seqs[0])
    # 旧代码（回滚期间）把旧字段推到更新的位置
    store._conn.execute(
        "UPDATE sessions SET compacted_through_seq = ?, compacted_summary = ? WHERE id = ?",
        (seqs[2], "回滚期间的新摘要", "s4"),
    )
    store._conn.commit()
    surface = store.context_surface("s4")
    assert surface["material_through_seq"] == seqs[2]
    assert surface["checkpoint"]["legacy"] is True
    assert surface["checkpoint"]["summary_md"] == "回滚期间的新摘要"


# ---------- 请求装配 ----------


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    harness.fake_llm = EchoLLM()
    harness.fake_llm.complete_text = VALID_SUMMARY
    harness.register_fakes()
    code_root = tmp_path / "code"
    code_root.mkdir()
    harness.kernel.config.agent.allowed_roots = [str(code_root)]
    harness.kernel.config.agent.default_workspace = str(code_root)
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def _chat(http: httpx.AsyncClient, session_id: str, text: str = "hi", **extra):
    items = [{"type": "message", "role": "user", "content": [{"type": "text", "text": text}]}]
    payload = {"session_id": session_id, "items": items, **extra}
    resp = await http.post("/api/v1/chat/stream", json=payload)
    assert resp.status_code == 200, resp.text
    await resp.aread()


def _plugin(harness):
    return harness.kernel.plugins.get("api.v1").instance


async def test_anchors_are_reinjected_verbatim_and_not_duplicated(client):
    http, harness = client
    store = _plugin(harness).store
    seqs = _fill(store, "s5")
    _commit(store, "s5", cutoff=seqs[2])

    await _chat(http, "s5", text="新一轮指令")
    request = harness.fake_llm.requests[-1]
    texts = [item.text() for item in request.items]
    # cutoff 之前的目标与最近用户指令逐字重注入，各只出现一次。
    assert texts.count("原始目标：修完差异并提交") == 1
    assert texts.count("继续，别动只读挂载") == 1
    # checkpoint 与 cutoff 之后的原文
    assert any("实现分档价" in text for text in texts)
    assert texts.count("先看文件") == 0
    assert "新一轮指令" in texts
    # 顺序固定：checkpoint 在 anchors 之前
    checkpoint_index = next(i for i, text in enumerate(texts) if "实现分档价" in text)
    anchor_index = texts.index("原始目标：修完差异并提交")
    assert checkpoint_index < anchor_index


async def test_pins_bring_tool_call_and_output_as_a_pair(client):
    http, harness = client
    store = _plugin(harness).store
    store.create_session(session_id="s6", title="t")
    call = store.add_item(
        session_id="s6",
        item_type="function_call",
        role="assistant",
        content=[],
        meta={"call_id": "c1", "name": "read", "arguments": {"path": "a.py"}},
    )
    output = store.add_item(
        session_id="s6",
        item_type="function_call_output",
        role="tool",
        content=[{"type": "text", "text": "原文代码"}],
        meta={"call_id": "c1"},
    )
    user = store.add_message(
        session_id="s6", role="user", content=[{"type": "text", "text": "继续"}]
    )
    cutoff = int(output["seq"])
    committed = store.commit_context_checkpoint(
        "s6",
        summary_md=VALID_SUMMARY,
        facts=[],
        anchors={"objective_seq": int(user["seq"]), "last_user_seq": int(user["seq"])},
        # 只钉结果：装配时必须把调用一起取回，否则厂商 400。
        pins=[{"seq": int(output["seq"]), "path": "a.py"}],
        material_from_seq=0,
        material_through_seq=cutoff,
        evidence_from_seq=0,
        evidence_through_seq=cutoff,
        trigger="pressure",
    )
    assert committed is not None
    assert int(call["seq"]) == cutoff - 1

    await _chat(http, "s6", text="补个测试")
    request = harness.fake_llm.requests[-1]
    types = [item.type for item in request.items]
    assert "function_call" in types and "function_call_output" in types
    call_index = types.index("function_call")
    output_index = types.index("function_call_output")
    assert call_index < output_index


async def test_reset_clears_anchors_and_old_history(client):
    http, harness = client
    store = _plugin(harness).store
    seqs = _fill(store, "s7")
    _commit(store, "s7", cutoff=seqs[2])

    reset = await http.post("/api/v1/sessions/s7/context/reset")
    assert reset.status_code == 200, reset.text
    reset_row = store._conn.execute(
        "SELECT * FROM context_checkpoints WHERE session_id = 's7' AND status = 'active'"
    ).fetchone()
    # reset 是硬边界：不挂到 reset 之前的 checkpoint 上，回滚链断开。
    assert reset_row["parent_id"] is None
    assert reset_row["facts_json"] == "[]"
    await _chat(http, "s7", text="重置后继续")
    request = harness.fake_llm.requests[-1]
    texts = [item.text() for item in request.items]
    assert any("上下文已由用户重置" in text for text in texts)
    assert "原始目标：修完差异并提交" not in texts
    assert "继续，别动只读挂载" not in texts
    assert "重置后继续" in texts


async def test_auto_compaction_persists_surface_for_next_turn(client):
    http, harness = client
    plugin = _plugin(harness)
    plugin.store.create_session(session_id="s8", title="t")
    await harness.load(COMPACTOR_DIR, config={"persist_surface": True})

    long_text = "旧消息" * 400
    for index in range(4):
        await _chat(http, "s8", text=f"{long_text}{index}", model="small")
        surface = plugin.store.context_surface("s8")
        if surface is not None:
            break
    assert surface is not None, "自动压缩应当落一条持久 checkpoint"
    assert surface["material_through_seq"] > 0
    assert "Primary Request and Intent" in surface["checkpoint"]["summary_md"]
    assert surface["facts"], "P1 facts 以 shadow 模式落库"
    assert surface["checkpoint"]["trigger"] == "pressure"
    events = (await http.get("/api/v1/sessions/s8/events")).json()["items"]
    compacted = [event for event in events if event["type"] == "context.compacted"]
    assert compacted, "压缩提交要进状态事件流"
    committed = compacted[-1]["payload"]["surface"]
    assert committed["material"]["from"] < committed["material"]["through"]
    assert committed["revision"] >= 1

    # 下一轮请求从 surface 装配：含 checkpoint，且 cutoff 之前的长文本不再出现。
    await _chat(http, "s8", text="继续", model="small")
    request = harness.fake_llm.requests[-1]
    texts = [item.text() for item in request.items]
    assert any("Primary Request and Intent" in text for text in texts)
    assert any("<facts>" in text for text in texts), "P2 起 facts 进入 checkpoint"
    assert texts.count(long_text + "0") == 0

    # anchored 校准的状态：每轮压缩都记录真实 usage 与请求估算。
    observed = plugin.store.context_surface("s8")
    assert observed["last_estimate_tokens"] and observed["last_estimate_tokens"] > 0
    assert observed["last_observed_tokens"] and observed["last_observed_tokens"] > 0
    assert observed["observed_at_seq"] is not None


async def test_second_generation_keeps_material_range_contiguous(client):
    http, harness = client
    plugin = _plugin(harness)
    plugin.store.create_session(session_id="s9", title="t")
    await harness.load(COMPACTOR_DIR, config={"persist_surface": True})

    refill = "长消息" * 500
    first = None
    for _ in range(4):
        await _chat(http, "s9", text=refill, model="small")
        first = plugin.store.context_surface("s9")
        if first is not None:
            break
    assert first is not None

    second = None
    for _ in range(3):
        await _chat(http, "s9", text=refill, model="small")
        candidate = plugin.store.context_surface("s9")
        if candidate is not None and candidate["revision"] > first["revision"]:
            second = candidate
            break
    assert second is not None, "第二次压缩应当推进 revision"
    previous = plugin.store._conn.execute(
        "SELECT * FROM context_checkpoints WHERE id = ?", (first["checkpoint_id"],)
    ).fetchone()
    current = plugin.store._conn.execute(
        "SELECT * FROM context_checkpoints WHERE id = ?", (second["checkpoint_id"],)
    ).fetchone()
    assert current["material_from_seq"] == previous["material_through_seq"]
    assert current["generation"] > previous["generation"]
    assert second["anchors"]["objective_seq"] == first["anchors"]["objective_seq"]


async def test_manual_compact_writes_surface_and_keeps_anchor(client):
    http, harness = client
    store = _plugin(harness).store
    await harness.load(COMPACTOR_DIR, config={"persist_surface": False})
    store.create_session(session_id="s10", title="t")
    for index in range(10):
        store.add_message(
            session_id="s10",
            role="user" if index % 2 == 0 else "assistant",
            content=[{"type": "text", "text": f"第 {index} 条消息"}],
        )
    resp = await http.post("/api/v1/sessions/s10/compact")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    surface = store.context_surface("s10")
    assert surface is not None
    assert surface["checkpoint"]["trigger"] == "manual"
    assert surface["material_through_seq"] == body["through_seq"]
    assert surface["anchors"]["objective_seq"] == 1

    await _chat(http, "s10", text="压缩后继续")
    texts = [item.text() for item in harness.fake_llm.requests[-1].items]
    assert texts.count("第 0 条消息") == 1
    assert any("实现分档价" in text for text in texts)


async def test_manual_compact_keeps_existing_facts(client):
    http, harness = client
    store = _plugin(harness).store
    await harness.load(COMPACTOR_DIR, config={"persist_surface": False})
    store.create_session(session_id="s11", title="t")
    for index in range(10):
        store.add_message(
            session_id="s11",
            role="user" if index % 2 == 0 else "assistant",
            content=[{"type": "text", "text": f"第 {index} 条消息"}],
        )
    committed = store.commit_context_checkpoint(
        "s11",
        summary_md=VALID_SUMMARY,
        facts=[{"kind": "constraint", "text": "不要动 /opt 只读挂载", "status": "active"}],
        anchors={"objective_seq": 1, "last_user_seq": 1},
        pins=[],
        material_from_seq=0,
        material_through_seq=1,
        evidence_from_seq=0,
        evidence_through_seq=1,
        trigger="pressure",
    )
    assert committed is not None
    resp = await http.post("/api/v1/sessions/s11/compact")
    assert resp.status_code == 200, resp.text
    surface = store.context_surface("s11")
    assert surface["checkpoint"]["trigger"] == "manual"
    assert [fact["text"] for fact in surface["facts"]] == ["不要动 /opt 只读挂载"]


def test_recount_flag_and_same_range_guard(store: SessionStore):
    seqs = _fill(store, "s12")
    committed = store.commit_context_checkpoint(
        "s12",
        summary_md=VALID_SUMMARY,
        facts=[],
        anchors={"objective_seq": 1, "last_user_seq": seqs[2]},
        pins=[],
        material_from_seq=0,
        material_through_seq=seqs[2],
        evidence_from_seq=0,
        evidence_through_seq=seqs[2],
        trigger="pressure",
        recount=True,
    )
    assert committed is not None
    surface = store.context_surface("s12")
    assert surface["checkpoint"]["recount"] is True
    assert store.context_recount_exists(
        "s12", material_from_seq=0, material_through_seq=seqs[2]
    )
    assert not store.context_recount_exists(
        "s12", material_from_seq=0, material_through_seq=seqs[1]
    )


def test_degradation_marks_poisoned_only_after_two_turns_and_reset_clears(store: SessionStore):
    store.create_session(session_id="s13", title="t")
    first = store.record_context_degradation("s13", degraded=True)
    assert first["streak"] == 1 and first["poisoned"] is False
    second = store.record_context_degradation("s13", degraded=True)
    assert second["streak"] == 2 and second["poisoned"] is True
    third = store.record_context_degradation("s13", degraded=False)
    assert third["streak"] == 0 and third["poisoned"] is True

    store.add_message(
        session_id="s13", role="user", content=[{"type": "text", "text": "hi"}]
    )
    store.set_compaction("s13", summary="重置", through_seq=1, trigger="reset")
    health = store.context_health("s13")
    assert health["poisoned"] is False and health["filler_degraded_streak"] == 0


async def test_pulse_exposes_poisoned_and_reset_clears_it(client):
    http, harness = client
    store = _plugin(harness).store
    store.create_session(session_id="s14", title="t")
    store.add_message(
        session_id="s14", role="user", content=[{"type": "text", "text": "hi"}]
    )
    store.record_context_degradation("s14", degraded=True)
    store.record_context_degradation("s14", degraded=True)
    pulse = (await http.get("/api/v1/sessions/s14/pulse")).json()
    assert pulse["context_health"]["poisoned"] is True

    reset = await http.post("/api/v1/sessions/s14/context/reset")
    assert reset.status_code == 200, reset.text
    pulse = (await http.get("/api/v1/sessions/s14/pulse")).json()
    assert pulse["context_health"]["poisoned"] is False


async def test_reset_is_forbidden_for_work_token_sessions(client):
    http, harness = client
    store = _plugin(harness).store
    store.create_session(session_id="s15", title="t")
    store.add_message(
        session_id="s15", role="user", content=[{"type": "text", "text": "hi"}]
    )
    store._conn.executescript(
        "CREATE TABLE IF NOT EXISTS work_tokens (id TEXT PRIMARY KEY, name TEXT NOT NULL);"
        "CREATE TABLE IF NOT EXISTS work_token_bindings ("
        " token_id TEXT NOT NULL, scope_type TEXT NOT NULL, scope_id TEXT NOT NULL,"
        " created_at TEXT NOT NULL, created_by TEXT NOT NULL DEFAULT 'local',"
        " note TEXT NOT NULL DEFAULT '',"
        " PRIMARY KEY (token_id, scope_type, scope_id));"
    )
    store._conn.execute(
        "INSERT INTO work_tokens (id, name) VALUES ('t1', 'agent')"
    )
    store._conn.execute(
        "INSERT INTO work_token_bindings (token_id, scope_type, scope_id, created_at)"
        " VALUES ('t1', 'session', 's15', '2027-01-01T00:00:00Z')"
    )
    store._conn.commit()
    resp = await http.post("/api/v1/sessions/s15/context/reset")
    assert resp.status_code == 403, resp.text


def test_degradation_poison_window_uses_ten_turns(store: SessionStore):
    store.create_session(session_id="s16", title="t")
    store.record_context_degradation("s16", degraded=True, turn_index=1)
    store.record_context_degradation("s16", degraded=False, turn_index=5)
    # 第 8 轮再次命中：距上次 7 轮，10 轮窗口内 → poisoned（即使不是连续）。
    second = store.record_context_degradation("s16", degraded=True, turn_index=8)
    assert second["poisoned"] is True

    store.create_session(session_id="s17", title="t")
    store.record_context_degradation("s17", degraded=True, turn_index=1)
    store.record_context_degradation("s17", degraded=False, turn_index=12)
    later = store.record_context_degradation("s17", degraded=True, turn_index=20)
    assert later["streak"] == 1 and later["poisoned"] is False


def test_legacy_backfill_after_reset_does_not_readd_old_anchors(store: SessionStore):
    """旧版本 reset 只写了 compacted_summary；新表回填时不能把 reset 前的目标捞回来。"""
    seqs = _fill(store, "s18")
    store.set_compaction(
        "s18",
        summary="上下文已由用户重置：此前的对话不再提供。",
        through_seq=seqs[2],
        trigger="reset",
    )
    store._conn.execute("DELETE FROM session_context_state WHERE session_id = 's18'")
    store._conn.execute("DELETE FROM context_checkpoints WHERE session_id = 's18'")
    store._conn.commit()

    surface = store.context_surface("s18")
    assert surface is not None
    assert surface["checkpoint"]["legacy"] is True
    assert surface["anchors"] == {"objective_seq": None, "last_user_seq": None}
    assert surface["checkpoint"]["material_from_seq"] == seqs[2]
    assert surface["checkpoint"]["evidence_from_seq"] == seqs[2]


def test_resolve_deferred_through_maps_history_and_turn_items():
    """延后落库：历史条目用 seq hint，本轮新条目用落库顺序里的 seq。"""
    from portico_api_v1 import resolve_deferred_through

    assert (
        resolve_deferred_through(
            {"cutoff_index": 3, "new_items_start": 10, "cutoff_seq_hint": 42}, []
        )
        == 42
    )
    assert (
        resolve_deferred_through(
            {"cutoff_index": 12, "new_items_start": 10, "cutoff_seq_hint": None},
            [100, 101, 102],
        )
        == 102
    )
    assert (
        resolve_deferred_through({"cutoff_index": 10, "new_items_start": 10}, [100])
        == 100
    )
    assert (
        resolve_deferred_through({"cutoff_index": 99, "new_items_start": 10}, [100])
        is None
    )
    assert resolve_deferred_through({}, []) is None

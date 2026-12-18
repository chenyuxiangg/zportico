"""契约测试：收件箱事件层（领取不删行、落定/放回、重建校验）。

对应 docs/dsh-alignment-spec.md 的判据 3、4、6、7：

- 判据 3：任何收尾之后不存在「已领取未落定」——落定或放回都把它们清掉；
- 判据 4：轮次在 step 开始前结束 → 已领取整批按领取顺序回到 next-turn 队首；
- 判据 6：带附件的插话不丢图（领取必须走完整 items）；
- 判据 7：重建 fold 拒绝越界坐标与跨队列重复标识，并用事件 seq 指出坏历史。
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"
sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_inbox import (  # noqa: E402
    EVENT_CLAIMED,
    EVENT_RELEASED,
    EVENT_SETTLED,
    EVENT_SPLICED,
    InboxProjectionError,
    fold_inbox_events,
)


class _QuietLLM(FakeLLMProvider):
    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(type="text.delta", index=0, text="好的")
        yield StreamEvent(type="usage", usage=Usage(input_tokens=1, output_tokens=1))
        yield StreamEvent(type="end", finish_reason="stop")


@pytest.fixture
async def client(make_harness):
    harness = make_harness()
    harness.fake_llm = _QuietLLM()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


def _plugin(harness):
    return harness.kernel.plugins.get("api.v1").instance


def _event(seq: int, etype: str, payload: dict) -> dict:
    return {"stream_seq": seq, "type": etype, "payload": payload}


def _inserted(ident: str, text: str = "x") -> dict:
    return {"id": ident, "text": text, "created_at": "2026-01-01T00:00:00Z"}


# ---------- 纯折叠：坏历史必须响亮失败（判据 7） ----------


def test_fold_rejects_out_of_range_splice_and_reports_seq():
    events = [
        _event(11, EVENT_SPLICED, {"target": "next_turn", "start": 0, "inserted": [_inserted("a")]}),
        # 队列里只有 1 条，起点却写 5：这条历史是坏的。
        _event(12, EVENT_SPLICED, {"target": "next_turn", "start": 5, "inserted": [_inserted("b")]}),
    ]
    with pytest.raises(InboxProjectionError) as excinfo:
        fold_inbox_events(events)
    assert excinfo.value.seq == 12


def test_fold_rejects_duplicate_id_across_queues():
    events = [
        _event(21, EVENT_SPLICED, {"target": "next_turn", "start": 0, "inserted": [_inserted("a")]}),
        _event(22, EVENT_SPLICED, {"target": "next_step", "start": 0, "inserted": [_inserted("a")]}),
    ]
    with pytest.raises(InboxProjectionError) as excinfo:
        fold_inbox_events(events)
    assert excinfo.value.seq == 22
    assert "重复" in excinfo.value.reason


def test_fold_rejects_settling_an_unclaimed_item():
    events = [
        _event(31, EVENT_SPLICED, {"target": "next_turn", "start": 0, "inserted": [_inserted("a")]}),
        _event(32, EVENT_SETTLED, {"id": "a", "claim_id": "c1"}),
    ]
    with pytest.raises(InboxProjectionError) as excinfo:
        fold_inbox_events(events)
    assert excinfo.value.seq == 32


def test_fold_rejects_out_of_range_release_coordinate():
    """放回坐标越界同样要报错：这条路径只有 `_index` 的上界检查兜着。

    （splice 的越界还有 `start + removed_count` 那道检查，放回没有——所以这条用例
    是上界检查的独立观测点。）
    """
    events = [
        _event(61, EVENT_SPLICED, {"target": "next_turn", "start": 0, "inserted": [_inserted("a")]}),
        _event(62, EVENT_CLAIMED, {"id": "a", "claim_id": "c1"}),
        _event(
            63,
            EVENT_RELEASED,
            {"id": "a", "claim_id": "c1", "target": "next_turn", "start": 99},
        ),
    ]
    with pytest.raises(InboxProjectionError) as excinfo:
        fold_inbox_events(events)
    assert excinfo.value.seq == 63


def test_fold_rejects_unknown_inbox_event_type():
    events = [_event(41, "agent/inbox/teleported", {"id": "a"})]
    with pytest.raises(InboxProjectionError) as excinfo:
        fold_inbox_events(events)
    assert excinfo.value.seq == 41


def test_fold_replays_claim_settle_and_release():
    events = [
        _event(51, EVENT_SPLICED, {"target": "next_turn", "start": 0, "inserted": [_inserted("a")]}),
        _event(52, EVENT_SPLICED, {"target": "next_turn", "start": 1, "inserted": [_inserted("b")]}),
        _event(53, EVENT_CLAIMED, {"id": "a", "claim_id": "c1"}),
        _event(54, EVENT_SETTLED, {"id": "a", "claim_id": "c1"}),
    ]
    state = fold_inbox_events(events)
    assert [entry.id for entry in state.queues["next_turn"]] == ["b"]
    assert state.claimed == {}


# ---------- 事件 + 投影（判据 3、4、6） ----------


async def test_claim_does_not_delete_and_recovery_puts_it_back(client):
    """领取只是追加事件：条目仍在（state=claimed），进程重启后放回队首。"""
    http, harness = client
    plugin = _plugin(harness)
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    plugin.inbox.enqueue(sid, target="next_turn", text="排队一")
    plugin.inbox.enqueue(sid, target="next_turn", text="排队二")

    claim = plugin.inbox.claim(sid, target="next_turn", limit=1)
    assert claim is not None and len(claim.entries) == 1
    assert claim.entries[0].text == "排队一"

    listed = plugin.inbox.list(sid)
    assert [(row["text"], row["state"]) for row in listed] == [
        ("排队二", "queued"),
        ("排队一", "claimed"),
    ]
    # 事件里确实有一条 claimed，而不是「读出来就删」。
    kinds = [event["type"] for event in plugin.store.inbox_events(sid)]
    assert kinds.count(EVENT_CLAIMED) == 1

    # 模拟进程重启：领取它的轮次已经不存在。
    assert plugin.inbox.recover_claimed(sid) == 1
    listed = plugin.inbox.list(sid)
    assert [(row["text"], row["state"]) for row in listed] == [
        ("排队一", "queued"),
        ("排队二", "queued"),
    ]


async def test_release_returns_the_batch_to_next_turn_head_in_claim_order(client):
    """判据 4：放回按领取顺序回到 next-turn 队首，排在原有条目之前。"""
    http, harness = client
    plugin = _plugin(harness)
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    plugin.inbox.enqueue(sid, target="next_turn", text="原有的")
    plugin.inbox.enqueue(sid, target="next_step", text="插话一")
    plugin.inbox.enqueue(sid, target="next_step", text="插话二")

    claim = plugin.inbox.claim(sid, target="next_step")
    assert claim is not None
    assert [entry.text for entry in claim.entries] == ["插话一", "插话二"]
    assert plugin.inbox.claimed_entries(sid)  # 已领取未落定

    assert plugin.inbox.release(sid, claim.claim_id, reason="turn_ended") == 2
    assert plugin.inbox.claimed_entries(sid) == []  # 判据 3：收尾后不留已领取未落定
    assert [row["text"] for row in plugin.inbox.list(sid)] == ["插话一", "插话二", "原有的"]

    # 落定同样清掉已领取未落定。
    claim = plugin.inbox.claim(sid, target="next_turn", limit=1)
    assert claim is not None
    assert plugin.inbox.settle(sid, claim.claim_id, reason="turn_started") == 1
    assert plugin.inbox.claimed_entries(sid) == []
    assert [row["text"] for row in plugin.inbox.list(sid)] == ["插话二", "原有的"]


async def test_settle_and_release_are_idempotent(client):
    """重复落定/放回不报错也不重复写：崩溃恢复路径会重复调用。"""
    http, harness = client
    plugin = _plugin(harness)
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    plugin.inbox.enqueue(sid, target="next_turn", text="一条")
    claim = plugin.inbox.claim(sid, target="next_turn", limit=1)
    assert claim is not None
    assert plugin.inbox.settle(sid, claim.claim_id) == 1
    assert plugin.inbox.settle(sid, claim.claim_id) == 0
    assert plugin.inbox.release(sid, claim.claim_id) == 0
    assert plugin.inbox.list(sid) == []


async def test_steering_keeps_attachment_items(client):
    """判据 6：带附件的插话走完整 items，只取 text 会把图丢掉。"""
    http, harness = client
    plugin = _plugin(harness)
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    items = [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "text", "text": "看这张图"},
                {"type": "image", "vendor": {"attachment_id": "att_1"}},
            ],
        }
    ]
    plugin.inbox.enqueue(sid, target="next_step", text="看这张图", items=items)

    inbox = harness.kernel.capabilities.require("session_inbox")
    claim = inbox.take_steering(sid)
    assert claim is not None and claim.claim_id
    assert len(claim.items) == 1
    parts = claim.items[0].content
    assert [part.type for part in parts] == ["text", "image"]
    assert parts[1].vendor["attachment_id"] == "att_1"


async def test_projection_is_rebuilt_from_events(client):
    """投影表是可重建的缓存：删掉它，按事件重放能原样恢复。"""
    http, harness = client
    plugin = _plugin(harness)
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    plugin.inbox.enqueue(sid, target="next_turn", text="一")
    plugin.inbox.enqueue(sid, target="next_step", text="二")
    before = plugin.inbox.list(sid)

    with plugin.store.connection() as conn:
        conn.execute("DELETE FROM inbox_projection WHERE session_id = ?", (sid,))
    assert plugin.inbox.list(sid) == before  # list 走事件折叠，不依赖投影

    plugin.inbox.rebuild(sid)
    rows = plugin.store._conn.execute(  # noqa: SLF001 - 断言投影确实被写回
        "SELECT id, target, state FROM inbox_projection WHERE session_id = ? ORDER BY target",
        (sid,),
    ).fetchall()
    assert [(row["target"], row["state"]) for row in rows] == [
        ("next_step", "queued"),
        ("next_turn", "queued"),
    ]


async def test_broken_history_fails_loudly_with_the_offending_seq(client):
    """坏历史不许静默丢：重建抛错，接口 500 并带上出错的事件 seq。"""
    http, harness = client
    plugin = _plugin(harness)
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    plugin.inbox.enqueue(sid, target="next_turn", text="一")
    bad = plugin.store.append_state_event(
        session_id=sid,
        type=EVENT_SPLICED,
        payload={"target": "next_turn", "start": 99, "removed_count": 0, "inserted": []},
    )

    with pytest.raises(InboxProjectionError) as excinfo:
        plugin.inbox.rebuild(sid)
    assert excinfo.value.seq == bad["stream_seq"]

    response = await http.get(f"/api/v1/sessions/{sid}/inbox")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "inbox_history_broken"

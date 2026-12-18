"""契约测试：停止时的队列语义（DSH 的 keepInbox）。

- 用户主动停止**默认丢弃**排队输入：每条记 `agent/inbox/discarded`（可追溯）；
- `keep_inbox=true` 才保留队列，等下一次用户动作再派发；
- 已经在某一轮手里的领取（claimed）不会因为取消被放回队列：停止并丢弃时它被
  **落定**（DSH：清空队列的取消会落定领取），否则用户明确不要的输入会复活；
- 意图只活在被取消的那一轮里：轮次收尾后普通放回照常回到队首。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "开始"}]}]


class HangingLLM(FakeLLMProvider):
    """`hang=True` 时挂着（模拟长轮），`hang=False` 时正常回一段。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.hang = True

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(type="text.delta", index=0, text="开始")
        self.started.set()
        if self.hang:
            await asyncio.Event().wait()
        yield StreamEvent(type="usage", usage=Usage(input_tokens=3, output_tokens=1))
        yield StreamEvent(type="end", finish_reason="stop")


@pytest.fixture
async def client(make_harness):
    harness = make_harness()
    slow = HangingLLM()
    harness.fake_llm = slow
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, slow, harness
    await harness.stop()


def _plugin(harness):
    return harness.kernel.plugins.get("api.v1").instance


def _inbox_types(harness, session_id: str) -> list[str]:
    return [str(event["type"]) for event in _plugin(harness).store.inbox_events(session_id)]


async def _start_turn(http: httpx.AsyncClient, slow: HangingLLM, session_id: str):
    async def consume() -> None:
        try:
            response = await http.post(
                "/api/v1/chat/stream", json={"session_id": session_id, "items": USER_ITEMS}
            )
            await response.aread()
        except Exception:  # noqa: BLE001 - 被取消时连接被掐断是预期结果
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(slow.started.wait(), timeout=10)
    return task


async def test_stop_discards_queue_by_default(client):
    """省略 keep_inbox：排队输入被丢弃，事件里逐条记 discarded。"""
    http, slow, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    base = f"/api/v1/sessions/{sid}/inbox"
    task = await _start_turn(http, slow, sid)

    await http.post(base, json={"text": "下一轮再问"})
    await http.post(base, json={"text": "插一句", "target": "next_step"})

    body = (await http.post("/api/v1/chat/stop", json={"session_id": sid})).json()
    assert body["stopped"] is True
    assert body["discarded"] == 2
    await asyncio.wait_for(task, timeout=10)
    await asyncio.sleep(0.3)

    assert (await http.get(base)).json()["items"] == []
    discarded = [
        event
        for event in _plugin(harness).store.inbox_events(sid)
        if event["type"] == "agent/inbox/discarded"
    ]
    assert len(discarded) == 2
    assert {event["payload"]["outcome"] for event in discarded} == {"canceled"}


async def test_stop_keep_inbox_true_preserves_queue(client):
    """keep_inbox=true：队列原样保留，discarded 为 0，且 runner 不自动派发。"""
    http, slow, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    base = f"/api/v1/sessions/{sid}/inbox"
    task = await _start_turn(http, slow, sid)

    await http.post(base, json={"text": "留着"})

    body = (
        await http.post("/api/v1/chat/stop", json={"session_id": sid, "keep_inbox": True})
    ).json()
    assert body["stopped"] is True
    assert body["discarded"] == 0
    await asyncio.wait_for(task, timeout=10)
    await asyncio.sleep(0.3)

    assert [item["text"] for item in (await http.get(base)).json()["items"]] == ["留着"]


async def test_stop_explicit_false_matches_default(client):
    """显式 keep_inbox=false 与省略同义（老客户端传 false 不会被反向保留）。"""
    http, slow, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    base = f"/api/v1/sessions/{sid}/inbox"
    task = await _start_turn(http, slow, sid)

    await http.post(base, json={"text": "丢掉"})

    body = (
        await http.post("/api/v1/chat/stop", json={"session_id": sid, "keep_inbox": False})
    ).json()
    assert body["discarded"] == 1
    await asyncio.wait_for(task, timeout=10)
    assert (await http.get(base)).json()["items"] == []


async def test_stop_settles_in_flight_claim_instead_of_releasing(client):
    """停止并丢弃时，在飞的领取被落定而不是放回队首（否则用户不要的输入会复活）。"""
    http, slow, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    base = f"/api/v1/sessions/{sid}/inbox"
    task = await _start_turn(http, slow, sid)

    await http.post(base, json={"text": "排队的"})
    await http.post(base, json={"text": "在飞的那条", "target": "next_step"})
    capability = harness.kernel.capabilities.require("session_inbox")
    claim = capability.take_steering(sid)
    assert claim is not None
    claimed_id = _plugin(harness).inbox.claimed_entries(sid)[0].id

    body = (await http.post("/api/v1/chat/stop", json={"session_id": sid})).json()
    assert body["discarded"] == 1  # 只有还在排队的那条算 discarded
    await asyncio.wait_for(task, timeout=10)
    await asyncio.sleep(0.3)

    assert (await http.get(base)).json()["items"] == []
    events = _plugin(harness).store.inbox_events(sid)
    assert not [event for event in events if event["type"] == "agent/inbox/released"]
    settled = [
        event
        for event in events
        if event["type"] == "agent/inbox/settled" and event["payload"]["id"] == claimed_id
    ]
    assert len(settled) == 1
    assert settled[0]["payload"]["reason"] == "stop_discarded"


async def test_stop_when_idle_still_discards_queue(client):
    """没有轮次在跑时停止：stopped=false，但排队输入照样被丢弃。"""
    http, _, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    base = f"/api/v1/sessions/{sid}/inbox"
    await http.post(base, json={"text": "a"})
    await http.post(base, json={"text": "b"})

    body = (await http.post("/api/v1/chat/stop", json={"session_id": sid})).json()
    assert body["stopped"] is False
    assert body["discarded"] == 2
    assert (await http.get(base)).json()["items"] == []


async def test_release_during_stop_discard_becomes_settle(client):
    """意图期内的放回改落定：这一轮收尾不会把已丢弃的输入塞回队列。"""
    http, _, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    base = f"/api/v1/sessions/{sid}/inbox"
    plugin = _plugin(harness)

    await http.post(base, json={"text": "在飞的那条"})
    claim = plugin.inbox.claim(sid, target="next_turn", limit=1)
    assert claim is not None

    plugin._stop_discards.add(sid)  # noqa: SLF001 - 模拟「刚点了停止并丢弃」
    try:
        plugin._release_inbox_claim(sid, claim.claim_id, "turn_ended")  # noqa: SLF001
    finally:
        plugin._stop_discards.discard(sid)  # noqa: SLF001

    assert (await http.get(base)).json()["items"] == []
    last = plugin.store.inbox_events(sid)[-1]
    assert last["type"] == "agent/inbox/settled"
    assert last["payload"]["reason"] == "stop_discarded:turn_ended"


async def test_no_new_claims_during_stop_discard(client):
    """意图期内不再领新的插话；意图清掉后领取照常。"""
    http, _, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    base = f"/api/v1/sessions/{sid}/inbox"
    plugin = _plugin(harness)
    capability = harness.kernel.capabilities.require("session_inbox")

    await http.post(base, json={"text": "插一句", "target": "next_step"})
    plugin._stop_discards.add(sid)  # noqa: SLF001
    try:
        assert capability.take_steering(sid) is None
    finally:
        plugin._stop_discards.discard(sid)  # noqa: SLF001

    claim = capability.take_steering(sid)
    assert claim is not None
    assert [item["text"] for item in (await http.get(base)).json()["items"]] == ["插一句"]


async def test_intent_does_not_leak_after_turn_ends(client):
    """意图随被取消的轮次结束而清掉：之后的普通放回仍然回到队首。"""
    http, slow, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    base = f"/api/v1/sessions/{sid}/inbox"
    plugin = _plugin(harness)
    capability = harness.kernel.capabilities.require("session_inbox")

    task = await _start_turn(http, slow, sid)
    await http.post(base, json={"text": "被丢掉的"})
    await http.post("/api/v1/chat/stop", json={"session_id": sid})
    await asyncio.wait_for(task, timeout=10)
    await asyncio.sleep(0.3)
    assert plugin._stop_discards == set()  # noqa: SLF001

    await http.post(base, json={"text": "之后的插话", "target": "next_step"})
    claim = capability.take_steering(sid)
    assert claim is not None
    capability.release_steering(sid, claim.claim_id, "turn_ended")
    items = (await http.get(base)).json()["items"]
    assert [(item["text"], item["state"]) for item in items] == [("之后的插话", "queued")]

"""契约测试：会话收件箱（对齐 DSH inbox，阶段 2：事件 + 投影）。

- 生成中发消息进收件箱而不是 409；条目有序、可删、可提升为插话；
- 领取**不删行**：已领取未落定的条目仍能在 `/inbox` 里看到（state=claimed）；
- `/inbox/claim` 已移除（领取只发生在服务端的轮次/步骤边界）；
- 停止默认丢弃排队输入（DSH 的 keepInbox）；`keep_inbox=true` 才保留队列。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.types import InboxClaim, StreamEvent, Usage
from portico.sdk import CanonicalRequest

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"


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


USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "开始"}]}]


async def _start_turn(http: httpx.AsyncClient, slow: HangingLLM, session_id: str):
    async def consume() -> None:
        try:
            response = await http.post(
                "/api/v1/chat/stream", json={"session_id": session_id, "items": USER_ITEMS}
            )
            await response.aread()
        except Exception:  # noqa: BLE001
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(slow.started.wait(), timeout=10)
    return task


async def test_inbox_accepts_messages_while_running(client):
    http, slow, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    task = await _start_turn(http, slow, session["id"])

    assert (await http.get(f"/api/v1/sessions/{session['id']}/status")).json()["running"] is True

    first = await http.post(
        f"/api/v1/sessions/{session['id']}/inbox", json={"text": "第二个问题"}
    )
    assert first.status_code == 201, first.text
    assert first.json()["target"] == "next_turn"
    assert first.json()["state"] == "queued"
    await http.post(f"/api/v1/sessions/{session['id']}/inbox", json={"text": "第三个问题"})

    items = (await http.get(f"/api/v1/sessions/{session['id']}/inbox")).json()["items"]
    assert [item["text"] for item in items] == ["第二个问题", "第三个问题"]

    # 插话：提升为 next_step
    steered = await http.post(
        f"/api/v1/sessions/{session['id']}/inbox/{items[1]['id']}/steer"
    )
    assert steered.status_code == 200
    assert steered.json()["target"] == "next_step"

    # 停止当前轮后队列还在：显式 keep_inbox=true（省略时默认丢弃，见 test_api_v1_stop_inbox.py）
    await http.post(
        "/api/v1/chat/stop", json={"session_id": session["id"], "keep_inbox": True}
    )
    await asyncio.wait_for(task, timeout=10)
    remaining = (await http.get(f"/api/v1/sessions/{session['id']}/inbox")).json()["items"]
    assert [item["text"] for item in remaining] == ["第二个问题", "第三个问题"]


async def test_inbox_validation_removal_and_removed_claim_endpoint(client):
    http, _, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    base = f"/api/v1/sessions/{session['id']}/inbox"

    assert (await http.post(base, json={"text": " "})).status_code == 400
    assert (await http.post(base, json={"text": "x" * 200_001})).status_code == 400
    assert (await http.post("/api/v1/sessions/sess_missing/inbox", json={"text": "x"})).status_code == 404

    # `/inbox/claim` 已移除：领取只发生在服务端（DSH 没有「交给客户端自己发」）。
    # 路径现在落到 `DELETE /inbox/{item_id}` 上，所以是 405 而不是 404——重点是它不再发消息。
    claim_response = await http.post(f"{base}/claim")
    assert claim_response.status_code in (404, 405), claim_response.text
    assert (await http.get(base)).json()["items"] == []

    await http.post(base, json={"text": "a"})
    await http.post(base, json={"text": "b"})
    item = (await http.post(base, json={"text": "c"})).json()
    assert (await http.delete(f"{base}/{item['id']}")).status_code == 204
    assert (await http.delete(f"{base}/{item['id']}")).status_code == 404
    assert [row["text"] for row in (await http.get(base)).json()["items"]] == ["a", "b"]

    # 已领取未落定的条目不能删：它已经在某一轮手里了。
    plugin = harness.kernel.plugins.get("api.v1").instance
    claim = plugin.inbox.claim(session["id"], target="next_turn", limit=1)
    assert claim is not None
    claimed_id = claim.entries[0].id
    listed = (await http.get(base)).json()["items"]
    claimed = next(row for row in listed if row["id"] == claimed_id)
    assert claimed["state"] == "claimed"
    assert (await http.delete(f"{base}/{claimed_id}")).status_code == 409
    assert (await http.post(f"{base}/{claimed_id}/steer")).status_code == 409


async def test_steering_capability_feeds_pipeline(client):
    """next_step 由 api.v1 能力交给管线：领取带 claim_id，条目整条进当前轮。"""
    http, _, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    base = f"/api/v1/sessions/{session['id']}/inbox"
    await http.post(base, json={"text": "顺便看一下 README", "target": "next_step"})
    await http.post(base, json={"text": "下一轮再问"})

    inbox = harness.kernel.capabilities.require("session_inbox")
    claim = inbox.take_steering(session["id"])
    assert isinstance(claim, InboxClaim)
    assert claim.claim_id
    assert [item.content[0].text for item in claim.items] == ["顺便看一下 README"]

    # 领取不删行：条目还在，只是状态变成 claimed；next_turn 原样保留。
    items = (await http.get(base)).json()["items"]
    assert [(row["text"], row["state"]) for row in items] == [
        ("下一轮再问", "queued"),
        ("顺便看一下 README", "claimed"),
    ]

    # 放回：整批回到 next-turn 队首。
    inbox.release_steering(session["id"], claim.claim_id, "turn_ended")
    items = (await http.get(base)).json()["items"]
    assert [(row["text"], row["state"]) for row in items] == [
        ("顺便看一下 README", "queued"),
        ("下一轮再问", "queued"),
    ]

    await http.post(base, json={"text": "插一句", "target": "next_step"})
    request = CanonicalRequest(
        id="req_steer", trace_id="trace_steer", conversation_id=session["id"], model="fake", items=[]
    )
    injected = harness.kernel.pipeline._take_steering(request)  # noqa: SLF001 - 断言注入结果
    assert injected is not None
    assert [item.role for item in injected.items] == ["user"]
    assert [item.content[0].text for item in injected.items] == ["插一句"]


async def test_runner_dispatches_queue_without_client(client):
    """入队后由网关自己开下一轮：不需要前端再发任何请求。"""
    http, slow, harness = client
    slow.hang = False
    session = (await http.post("/api/v1/sessions", json={})).json()
    base = f"/api/v1/sessions/{session['id']}/inbox"

    await http.post(base, json={"text": "后台跑这一条"})
    # 给 runner 一点时间：它自己 claim + 跑一轮 + 落库
    for _ in range(60):
        await asyncio.sleep(0.1)
        items = (await http.get(base)).json()["items"]
        rows = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
        if not items and any(row["role"] == "assistant" for row in rows):
            break

    rows = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
    assert [row["role"] for row in rows] == ["user", "assistant"]
    assert rows[0]["content"][0]["text"] == "后台跑这一条"
    assert (await http.get(base)).json()["items"] == []


async def test_stop_pauses_runner_until_next_user_action(client):
    """keep_inbox=true 时队列保住且不再自动派发；下一次入队才重新唤醒。"""
    http, slow, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    base = f"/api/v1/sessions/{session['id']}/inbox"
    task = await _start_turn(http, slow, session["id"])

    await http.post(base, json={"text": "停止后应该保留"})
    await http.post(
        "/api/v1/chat/stop", json={"session_id": session["id"], "keep_inbox": True}
    )
    await asyncio.wait_for(task, timeout=10)
    await asyncio.sleep(0.5)
    slow.hang = False  # 之后排队的消息要能真的跑完

    # 队列还在，且没有被 runner 悄悄跑掉
    assert [item["text"] for item in (await http.get(base)).json()["items"]] == [
        "停止后应该保留"
    ]
    rows = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
    assert len(rows) == 2  # 只有被停掉的那一轮（user + cancelled assistant）

    # 新的入队 = 用户动作：runner 继续把队列跑完
    await http.post(base, json={"text": "再来一条"})
    for _ in range(80):
        await asyncio.sleep(0.1)
        if (await http.get(base)).json()["items"] == []:
            break
    assert (await http.get(base)).json()["items"] == []


async def test_busy_session_queues_instead_of_conflict(client):
    """会话正忙时 /chat/stream 不再 409：消息进收件箱，回 queued 事件。"""
    http, slow, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    base = f"/api/v1/sessions/{session['id']}/inbox"
    task = await _start_turn(http, slow, session["id"])

    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "items": [
                {"type": "message", "role": "user", "content": [{"type": "text", "text": "忙时发的"}]}
            ],
        },
    )
    assert response.status_code == 200
    assert b"event: queued" in response.content
    assert b'"finish_reason":"queued"' in response.content
    items = (await http.get(f"/api/v1/sessions/{session['id']}/inbox")).json()["items"]
    assert [item["text"] for item in items] == ["忙时发的"]

    slow.hang = False
    stopped = (
        await http.post("/api/v1/chat/stop", json={"session_id": session["id"]})
    ).json()
    # 停止默认丢弃排队输入：这条「忙时发的」不会再被 runner 跑掉。
    assert stopped["discarded"] == 1
    await asyncio.wait_for(task, timeout=10)
    assert (await http.get(base)).json()["items"] == []
    # 停止会让 runner 暂停；再来一条新入队（用户动作）把它唤醒，队列被跑完
    await http.post(
        f"/api/v1/sessions/{session['id']}/inbox", json={"text": "唤醒"}
    )
    for _ in range(80):
        await asyncio.sleep(0.1)
        if (await http.get(f"/api/v1/sessions/{session['id']}/inbox")).json()["items"] == []:
            break
    assert (await http.get(f"/api/v1/sessions/{session['id']}/inbox")).json()["items"] == []

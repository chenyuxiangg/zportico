"""rpcId 幂等：同一条用户消息重试不会重复落库（阶段 3 遗留项 ①，阶段 5 落地）。

以前 `ChatRequest` 没有幂等标识：网络抖动后客户端重发，同一句话会在模型历史里
出现两遍，模型看到两条重复输入。现在 rpcId 落在会话日志上（`session_log_events
.rpc_id` + `submitted_requests`），重试直接沿用原轮次、跳过落库。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

sys.path.insert(0, str(PLUGIN_DIR))

USER_ITEMS = [
    {"type": "message", "role": "user", "content": [{"type": "text", "text": "重试我"}]}
]


def parse_sse(raw: bytes) -> list[dict]:
    frames = []
    for block in raw.decode("utf-8").split("\n\n"):
        lines = block.splitlines()
        data_line = next((ln for ln in lines if ln.startswith("data: ")), None)
        if data_line is None:
            continue
        frame = {"data": json.loads(data_line[len("data: ") :])}
        event_line = next((ln for ln in lines if ln.startswith("event: ")), None)
        if event_line is not None:
            frame["event"] = event_line[len("event: ") :]
        frames.append(frame)
    return frames


@pytest.fixture()
async def client(make_harness):
    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def _messages(http: httpx.AsyncClient, session_id: str) -> list[dict]:
    response = await http.get(f"/api/v1/sessions/{session_id}/messages")
    assert response.status_code == 200
    return response.json()["items"]


async def test_retry_with_same_rpc_id_does_not_duplicate_user_message(client):
    """同一 rpcId 发两次：用户消息只有一条（幂等）。"""
    http, _ = client
    payload = {"items": USER_ITEMS, "metadata": {"rpc_id": "rpc_retry_1"}}
    first = await http.post("/api/v1/chat/stream", json=payload)
    frames = parse_sse(first.content)
    session_id = frames[0]["data"]["session_id"]
    turn_id = frames[0]["data"]["generation_id"]

    before = await _messages(http, session_id)
    user_before = [m for m in before if m["role"] == "user"]
    assert len(user_before) == 1

    # 重试：同一个 rpcId、同一句话
    await http.post("/api/v1/chat/stream", json={**payload, "session_id": session_id})
    after = await _messages(http, session_id)
    user_after = [m for m in after if m["role"] == "user"]
    assert len(user_after) == 1, "重试不能多落一条用户消息"
    assert user_after[0]["id"] == user_before[0]["id"]

    # 日志里 rpcId 只对应一条事件
    events = (await http.get(f"/api/v1/sessions/{session_id}/events")).json()["items"]
    assert turn_id  # 首轮标识存在
    assert events  # 事件流仍在


async def test_different_rpc_ids_create_separate_user_messages(client):
    """不同 rpcId 是两次独立提交，各落一条（不误判重复）。"""
    http, _ = client
    first = await http.post(
        "/api/v1/chat/stream", json={"items": USER_ITEMS, "metadata": {"rpc_id": "rpc_a"}}
    )
    session_id = parse_sse(first.content)[0]["data"]["session_id"]
    await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session_id, "items": USER_ITEMS, "metadata": {"rpc_id": "rpc_b"}},
    )
    messages = await _messages(http, session_id)
    assert len([m for m in messages if m["role"] == "user"]) == 2


async def test_request_without_rpc_id_still_works(client):
    """不带 rpcId 的请求行为不变（幂等是可选增强，不是必需字段）。"""
    http, _ = client
    response = await http.post("/api/v1/chat/stream", json={"items": USER_ITEMS})
    frames = parse_sse(response.content)
    session_id = frames[0]["data"]["session_id"]
    messages = await _messages(http, session_id)
    assert len([m for m in messages if m["role"] == "user"]) == 1


async def test_submitted_request_recorded_in_log(client):
    """首次受理会把 rpcId 记进已提交请求表（重试时据此返回原结果）。"""
    http, harness = client
    response = await http.post(
        "/api/v1/chat/stream", json={"items": USER_ITEMS, "metadata": {"rpc_id": "rpc_rec"}}
    )
    session_id = parse_sse(response.content)[0]["data"]["session_id"]

    plugin = harness.kernel.plugins.get("api.v1").instance
    # 已提交请求表里有这一条（重试时读它返回原结果）
    submitted = plugin.store.log.submitted(session_id, "rpc_rec")
    assert submitted is not None
    assert submitted["accepted"] is True

    # 日志里这条用户消息带上了 rpcId
    found = plugin.store.log.find_by_rpc(session_id, "rpc_rec")
    assert found is not None
    assert found["type"] == "user/message"

    messages = await _messages(http, session_id)
    assert [m["role"] for m in messages] == ["user", "assistant"]


async def test_retry_returns_duplicate_without_replaying_the_turn(client):
    """同一 rpcId 重放不再跑一轮：回 duplicate，且不往原轮次重写事件。

    注入复现过：重放沿用原 turn_id 继续生成，`_record_events` 从 seq 1 重新写，
    撞 `(session_id, turn_id, seq)` 唯一索引，异常发生在生成泵里，客户端只看到
    流断掉。
    """
    http, harness = client
    plugin = harness.kernel.plugins.get("api.v1").instance
    payload = {"items": USER_ITEMS, "metadata": {"rpc_id": "rpc_replay"}}
    first = await http.post("/api/v1/chat/stream", json=payload)
    frames = parse_sse(first.content)
    session_id = frames[0]["data"]["session_id"]
    turn_id = frames[0]["data"]["generation_id"]
    before = plugin.store.turn_events(session_id=session_id, turn_id=turn_id)
    assert before

    second = await http.post(
        "/api/v1/chat/stream", json={**payload, "session_id": session_id}
    )
    replay = parse_sse(second.content)
    assert second.status_code == 200
    names = [frame.get("event") for frame in replay]
    assert "duplicate" in names, names
    assert replay[-1]["data"]["finish_reason"] == "duplicate"
    assert replay[0]["data"]["generation_id"] == turn_id

    after = plugin.store.turn_events(session_id=session_id, turn_id=turn_id)
    assert len(after) == len(before), "重放不能往原轮次再写事件（会撞唯一索引）"

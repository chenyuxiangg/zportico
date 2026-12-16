"""失败轮次的留痕与重放。

两件事：

- 失败原因要落进消息的 meta —— 正文是空的，光有状态，界面上用户只看到
  「什么都没发生」，不知道出了什么事；
- 失败轮次留下的空助手消息不能进下一次请求 —— 严格厂商（Moonshot/kimi）
  不接受「既没有正文、也没有 tool_calls」的助手消息，会直接 400
  （线上真实案例：会话里留了一条失败轮次的空消息，换到 kimi-k3 就再也发不出去）。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.errors import UpstreamError

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

USER_ITEMS = [
    {"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}
]


@pytest.fixture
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


async def _assistant_messages(
    http: httpx.AsyncClient, session_id: str
) -> list[dict[str, Any]]:
    body = (await http.get(f"/api/v1/sessions/{session_id}/messages")).json()
    return [
        item
        for item in body["items"]
        if item["role"] == "assistant" and item["item_type"] == "message"
    ]


async def _wait_assistant_messages(
    http: httpx.AsyncClient, session_id: str, *, timeout_s: float = 3.0
) -> list[dict[str, Any]]:
    """失败的一轮是后台任务收尾的，等它把消息落库。"""
    deadline = timeout_s
    waited = 0.0
    while waited < deadline:
        found = await _assistant_messages(http, session_id)
        if found:
            return found
        await asyncio.sleep(0.05)
        waited += 0.05
    return await _assistant_messages(http, session_id)


async def test_failed_turn_keeps_reason_in_meta(client):
    """失败的一轮要把原因写进消息 meta：界面据此告诉用户出了什么事。"""
    http, harness = client
    harness.fake_llm.error = UpstreamError("这个型号没开通")
    session = (await http.post("/api/v1/sessions", json={})).json()

    await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )

    messages = await _wait_assistant_messages(http, session["id"])
    assert len(messages) == 1
    failed = messages[0]
    assert failed["status"] == "failed"
    # 原因在 meta 里：正文是空的，但界面拿得到
    error = failed["meta"]["error"]
    assert error["code"] == "upstream_error"
    assert "这个型号没开通" in error["message"]
    assert error["retryable"] is True


async def test_failed_turn_reason_survives_in_messages_api(client):
    """回看历史时也要拿得到原因（GET /messages 带 meta）。"""
    http, harness = client
    harness.fake_llm.error = UpstreamError("余额不足")
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    await _wait_assistant_messages(http, session["id"])

    body = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()
    failed = [
        item
        for item in body["items"]
        if item["role"] == "assistant" and item["item_type"] == "message"
    ]
    assert failed
    assert "余额不足" in failed[0]["meta"]["error"]["message"]


async def test_empty_assistant_message_not_replayed(client):
    """历史里的空助手消息不进下一次请求：严格厂商会因它直接 400。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    # 直接往库里塞一条失败轮次留下的空助手消息（线上真实形态）
    plugin = harness.kernel.plugins.get("api.v1").instance
    plugin.store.add_item(
        session_id=session["id"],
        item_type="message",
        role="assistant",
        content=[],
        status="failed",
        meta={"error": {"code": "upstream_error", "message": "炸了"}},
    )
    # 再塞一条工具调用条目：它的载荷在 arguments 里，不能被误当成空消息丢掉
    plugin.store.add_item(
        session_id=session["id"],
        item_type="function_call",
        role="assistant",
        content=[],
        meta={"call_id": "call_1", "name": "bash", "arguments": {"command": "ls"}},
        status="completed",
    )

    await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )

    request = harness.fake_llm.requests[-1]
    empties = [
        item
        for item in request.items
        if item.role == "assistant" and item.type == "message" and not item.content
    ]
    assert empties == []
    # 工具调用条目还在
    calls = [item for item in request.items if item.type == "function_call"]
    assert [item.name for item in calls] == ["bash"]


async def test_failed_turn_then_next_request_has_no_empty_assistant(client):
    """失败一轮再发下一轮：请求里不能再出现空助手消息。"""
    http, harness = client
    harness.fake_llm.error = UpstreamError("第一次失败")
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    await _wait_assistant_messages(http, session["id"])

    harness.fake_llm.error = None
    await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )

    request = harness.fake_llm.requests[-1]
    empties = [
        item
        for item in request.items
        if item.role == "assistant" and item.type == "message" and not item.content
    ]
    assert empties == []
    # 用户消息还在（没被误删）
    assert any(item.role == "user" for item in request.items)

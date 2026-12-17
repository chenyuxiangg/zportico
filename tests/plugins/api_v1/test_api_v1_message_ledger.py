"""契约测试：落库归账（判据 5）。

规则：**只有 `role=assistant` 的条目能占用助手气泡 id 与 usage**。

注入进当前轮的 user 消息（插话 / goal round）带自己的标识落库——它是一条真实的
用户输入，不该顶掉这一轮的回答气泡，也不该把整轮的 usage 挂在自己头上。

观测点：落库行（id / role / usage）+ 那一轮的气泡 id（`turn.context` 里的
`message_id`，前端就是靠它把流式块换成正式气泡的）。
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


class TextLLM(FakeLLMProvider):
    """每轮回一段文本（没有工具调用，轮次会在收尾处排空插话）。"""

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(type="text.delta", index=0, text="收到")
        yield StreamEvent(type="usage", usage=Usage(input_tokens=9, output_tokens=3))
        yield StreamEvent(type="end", finish_reason="stop")


@pytest.fixture
async def client(make_harness):
    harness = make_harness()
    harness.fake_llm = TextLLM()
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


async def _run_turn(http: httpx.AsyncClient, session_id: str) -> None:
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session_id, "items": USER_ITEMS}
    )
    await response.aread()


async def test_injected_steering_message_is_persisted_as_user(client):
    """插话落库：role=user、带自己的标识、不占助手气泡、不带 usage。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    base = f"/api/v1/sessions/{sid}/inbox"

    steered = await http.post(
        base, json={"text": "顺便看一眼 README", "target": "next_step"}
    )
    assert steered.status_code == 201, steered.text
    steered_id = steered.json()["id"]

    # 第二条走「带 items」那条分支（附件/多段内容）：标识同样要落到条目 id。
    with_items = await http.post(
        base,
        json={
            "text": "带 items 的插话",
            "target": "next_step",
            "items": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "text", "text": "带 items 的插话"}],
                }
            ],
        },
    )
    assert with_items.status_code == 201, with_items.text
    with_items_id = with_items.json()["id"]

    await _run_turn(http, sid)

    rows = (await http.get(f"/api/v1/sessions/{sid}/messages")).json()["items"]
    assert [(row["role"], row["status"]) for row in rows] == [
        ("user", "completed"),
        ("assistant", "completed"),
        ("user", "completed"),
        ("user", "completed"),
        ("assistant", "completed"),
    ]

    # 这一轮的气泡 id：前端用它把流式块换成正式气泡。
    plugin = _plugin(harness)
    turn_id = rows[1]["turn_id"]
    context = plugin.store.turn_context(sid, turn_id)
    assert context is not None
    bubble_id = context["message_id"]

    assistant_first, injected, injected_items = rows[1], rows[2], rows[3]
    assert assistant_first["id"] == bubble_id
    assert assistant_first["usage"] is not None
    # 插话：自己的标识（收件箱条目 id）、没有 usage、不占气泡。
    assert injected["id"] == steered_id
    assert injected["id"] != bubble_id
    assert injected["usage"] is None
    assert injected["content"][0]["text"] == "顺便看一眼 README"
    assert injected_items["id"] == with_items_id
    assert injected_items["id"] != bubble_id
    assert injected_items["usage"] is None
    assert injected_items["content"][0]["text"] == "带 items 的插话"
    # 第二段助手正文也不占气泡（气泡只有一个）。
    assert rows[4]["id"] != bubble_id
    assert rows[4]["usage"] is not None


async def test_user_message_never_takes_the_assistant_bubble(client):
    """即使 user 条目排在最前，占用气泡的也必须是 assistant（归账按 role 判）。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    plugin = _plugin(harness)

    plugin._pending["req_probe"] = {  # noqa: SLF001 - 直接构造一轮的落库上下文
        "session_id": sid,
        "message_id": "msg_bubble",
        "parent_id": None,
        "turn_id": "turn_probe",
    }
    await plugin._on_llm_completed(  # noqa: SLF001 - 直接驱动落库钩子
        "llm.completed",
        {
            "request_id": "req_probe",
            "status": "completed",
            "usage": {"input_tokens": 5, "output_tokens": 2},
            "items": [
                {
                    "type": "message",
                    "role": "user",
                    "id": "inbox_entry_1",
                    "content": [{"type": "text", "text": "插进来的"}],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "回答"}],
                },
            ],
        },
    )

    rows = (await http.get(f"/api/v1/sessions/{sid}/messages")).json()["items"]
    assert [row["role"] for row in rows] == ["user", "assistant"]
    assert rows[0]["id"] == "inbox_entry_1"
    assert rows[0]["usage"] is None
    assert rows[1]["id"] == "msg_bubble"
    assert rows[1]["usage"] is not None


async def test_failure_marker_still_takes_the_bubble(client):
    """这一轮没有助手正文时，失败标记顶替气泡位置（不能被 user 消息顶掉）。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    plugin = _plugin(harness)

    plugin._pending["req_probe2"] = {  # noqa: SLF001
        "session_id": sid,
        "message_id": "msg_bubble2",
        "parent_id": None,
        "turn_id": "turn_probe2",
    }
    await plugin._on_llm_completed(  # noqa: SLF001
        "llm.completed",
        {
            "request_id": "req_probe2",
            "status": "failed",
            "error": {"code": "upstream_error", "message": "上游挂了"},
            "items": [
                {
                    "type": "message",
                    "role": "user",
                    "id": "inbox_entry_2",
                    "content": [{"type": "text", "text": "插进来的"}],
                },
            ],
        },
    )

    rows = (await http.get(f"/api/v1/sessions/{sid}/messages")).json()["items"]
    assert [row["role"] for row in rows] == ["user", "assistant"]
    assert rows[0]["id"] == "inbox_entry_2"
    assert rows[1]["id"] == "msg_bubble2"
    assert rows[1]["status"] == "failed"


async def test_user_message_row_carries_no_usage(client):
    """用户自己发的那条消息同样不带 usage（usage 是这一轮模型的账）。"""
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]

    await _run_turn(http, sid)

    rows = (await http.get(f"/api/v1/sessions/{sid}/messages")).json()["items"]
    user_rows = [row for row in rows if row["role"] == "user"]
    assert user_rows
    assert all(row["usage"] is None for row in user_rows)
    assert any(row["usage"] is not None for row in rows if row["role"] == "assistant")
    await asyncio.sleep(0)

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from helpers import write_plugin

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.plugins import load_manifest
from portico.kernel.stream_compact import expand_stream_records
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_trace import digest_text  # noqa: E402

INJECT_PLUGIN_CODE = """
from portico.kernel.types import CanonicalRequest
from portico.sdk import PluginBase, hook


class Plugin(PluginBase):
    @hook("on_llm_pre")
    async def inject(self, req: CanonicalRequest) -> CanonicalRequest:
        return req.with_system_block("policy", "注入的内容")
"""


DEPENDENT_CODE = """
from portico.sdk import PluginBase


class Plugin(PluginBase):
    async def setup(self, ctx):
        pass
"""

USER_ITEMS = [
    {"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}
]


def parse_sse(raw: bytes) -> list[dict[str, Any]]:
    """把 SSE 响应体解析成 [{id, event, data}]。"""
    frames: list[dict[str, Any]] = []
    for block in raw.decode("utf-8").split("\n\n"):
        if not block.strip() or block.lstrip().startswith(":"):
            continue
        frame: dict[str, Any] = {"data": {}}
        for line in block.splitlines():
            if line.startswith("id: "):
                frame["id"] = int(line[4:])
            elif line.startswith("event: "):
                frame["event"] = line[7:]
            elif line.startswith("data: "):
                frame["data"] = json.loads(line[6:])
        frames.append(frame)
    return frames


class DisconnectAfter:
    """在收到第 N 个响应分块后向应用发 http.disconnect，模拟客户端断开。"""

    def __init__(self, app: Any, after: int = 1) -> None:
        self.app = app
        self.after = after
        self.chunks = 0
        self.disconnected = False
        self.body_done = False
        self.completed = False

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        async def send_wrapper(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.body":
                if message.get("more_body"):
                    self.chunks += 1
                    if self.chunks >= self.after:
                        self.disconnected = True
                else:
                    self.completed = True
            await send(message)

        async def receive_wrapper() -> dict[str, Any]:
            if not self.body_done:
                message = await receive()
                if message["type"] == "http.request" and not message.get("more_body", False):
                    self.body_done = True
                return message
            while not self.disconnected:
                await asyncio.sleep(0.005)
            return {"type": "http.disconnect"}

        await self.app(scope, receive_wrapper, send_wrapper)
        if not self.completed:
            # 应用被中断：补一个结束帧，免得传输层断言失败
            await send({"type": "http.response.body", "body": b"", "more_body": False})


class FakeMeter:
    """带 summary 的假计量实现。"""

    def __init__(self) -> None:
        self.records: list[Any] = []
        self.calls: list[dict[str, Any]] = []

    async def record(self, usage: Any) -> None:
        self.records.append(usage)

    async def query(self, **filters: Any) -> list[dict[str, Any]]:
        return [r if isinstance(r, dict) else r.model_dump() for r in self.records]

    async def summary(
        self, since: str | None = None, until: str | None = None, group_by: str = "model"
    ) -> dict[str, Any]:
        self.calls.append({"since": since, "until": until, "group_by": group_by})
        return {
            "items": [
                {
                    "model": "fake-model",
                    "requests": 2,
                    "input_tokens": 20,
                    "output_tokens": 4,
                    "cost_usd": 0.01,
                }
            ],
            "totals": {
                "requests": 2,
                "input_tokens": 20,
                "output_tokens": 4,
                "cost_usd": 0.01,
            },
        }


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


async def test_events_are_recorded_for_each_turn(client):
    """一轮生成的事件要落进事件流，且 seq 与 SSE 帧 id 对齐。"""
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    frames = parse_sse(response.content)
    turn_id = frames[0]["data"]["generation_id"]

    body = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()
    events = body["items"]
    types = [event["type"] for event in events]
    assert types[0] == "turn.context"
    assert "assistant.stream" in types
    assert "usage" in types
    stream = next(event for event in events if event["type"] == "assistant.stream")
    chunks = expand_stream_records(stream["payload"]["records"])
    assert "".join(chunk["text"] for chunk in chunks if chunk["type"] == "text.delta") == "你好"
    # 落库事件的 seq 仍来自 SSE 帧 id（推理/工具参数分片会按轮合并，所以是子集；
    # turn.context 是 0；轨迹事件从 1e6 起排，不参与）
    frame_ids = sorted(frame["id"] for frame in frames if "id" in frame)
    event_seqs = sorted(event["seq"] for event in events if 0 < event["seq"] < 1_000_000)
    assert set(event_seqs) <= set(frame_ids)
    # 轨迹事件：一轮有 start/end 与至少一个 step
    assert "turn.start" in types and "turn.end" in types
    assert "step.start" in types and "step.end" in types
    # 上下文记着这一轮的消息与别名
    context = events[0]["payload"]
    assert context["turn_id"] == turn_id
    assert context["session_id"] == session["id"]
    assert context["message_id"]


async def test_event_stream_keeps_reasoning_that_messages_drop(client):
    """推理内容只在事件流里留痕：包进无损 assistant.stream，消息表只存正文。"""
    http, harness = client
    harness.fake_llm.script = [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="reasoning.delta", index=0, text="先想想"),
        StreamEvent(type="text.delta", index=0, text="你好"),
        StreamEvent(type="end", finish_reason="stop"),
    ]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    stream = next(event for event in events if event["type"] == "assistant.stream")
    chunks = expand_stream_records(stream["payload"]["records"])
    assert "".join(chunk["text"] for chunk in chunks if chunk["type"] == "reasoning.delta") == "先想想"

    messages = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
    assert all("先想想" not in str(message["content"]) for message in messages)


async def test_turn_can_be_replayed(client):
    """按轮次回放：拿到这一轮的全部事件。"""
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    turn_id = parse_sse(response.content)[0]["data"]["generation_id"]

    body = (await http.get(f"/api/v1/sessions/{session['id']}/turns/{turn_id}")).json()
    assert body["turn_id"] == turn_id
    assert body["session_id"] == session["id"]
    seqs = [event["seq"] for event in body["events"]]
    assert seqs == sorted(seqs)

    missing = await http.get(f"/api/v1/sessions/{session['id']}/turns/no-such-turn")
    assert missing.status_code == 404


async def test_events_are_removed_with_the_session(client):
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})
    assert (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    plugin = harness.kernel.plugins.get("api.v1").instance
    plugin.inbox.enqueue(session["id"], target="next_turn", text="排队")
    plugin.store.set_resume_marker(
        session_id=session["id"], turn_id=f"{session['id']}:req", title="删"
    )
    with plugin.store._conn:
        plugin.store._conn.execute(
            "INSERT INTO quality_gates"
            " (session_id, head_sha, passed, result_json, created_at)"
            " VALUES (?, 'head', 1, '{}', '2026-01-01T00:00:00Z')",
            (session["id"],),
        )

    assert (await http.delete(f"/api/v1/sessions/{session['id']}")).status_code == 204
    gone = await http.get(f"/api/v1/sessions/{session['id']}/events")
    assert gone.status_code == 404
    for table in ("messages", "session_events", "session_context", "inbox_projection",
                  "session_inbox", "quality_gates", "session_auto_resume"):
        count = plugin.store._conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE session_id = ?", (session["id"],)
        ).fetchone()[0]
        assert count == 0, table


async def test_events_endpoint_rejects_unknown_session(client):
    http, _ = client
    response = await http.get("/api/v1/sessions/no-such-session/events")
    assert response.status_code == 404


async def test_request_side_records_what_the_model_saw(client):
    """请求侧留痕：模型这一轮实际收到的模型、路由结果与消息都要在事件流里。"""
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    context = events[0]
    assert context["type"] == "turn.context"
    # 客户端要的别名与路由后真正用的部署，两个都记着
    assert context["payload"]["alias"] == "smart"
    request = context["payload"]["request"]
    assert request["requested_model"] == "smart"
    assert request["model"] == "fake/fake-model"
    assert request["deployment"]["provider"] == "fake"
    # 模型收到的条目留引用：类型 / 角色 / 字符数 / 摘要。逐字正文在 messages 里另有一份，
    # 每个模型回合不再复制一遍完整历史（实测单行 331 KB、单轮 91 MB）。
    roles = [item["role"] for item in request["items"]]
    assert "user" in roles
    text = USER_ITEMS[0]["content"][0]["text"]
    last_item = request["items"][-1]
    assert last_item["type"] == "message"
    assert last_item["chars"] == len(text)
    assert last_item["truncated"] is False
    assert last_item["digest"] == digest_text(text)
    assert "parts" not in last_item
    # header：本会话的第一份 header 带全量，后续同摘要的各行只留 ref。
    assert request["header"]["full"] is True
    assert request["header"]["ref"] is None
    assert "system_blocks" in request
    assert "tools" in request

    # 按轮回放拿到的也是同一份引用：两个接口都不再给逐字正文。
    turn = (
        await http.get(f"/api/v1/sessions/{session['id']}/turns/{context['turn_id']}")
    ).json()
    full = turn["events"][0]["payload"]

    assert full["request"]["items"] == request["items"]


async def test_compaction_trace_is_auditable(client):
    """压缩留痕要进事件流：模型这轮没看到的内容，用户得能查到。"""
    http, harness = client
    await harness.load(REPO_ROOT / "plugins" / "context_compaction")

    session = (await http.post("/api/v1/sessions", json={})).json()
    # 先灌几轮长历史，再用小窗口的模型触发裁剪
    for _ in range(3):
        await http.post(
            "/api/v1/chat/stream",
            json={
                "session_id": session["id"],
                "model": "small",
                "items": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "text", "text": "旧消息" * 500}],
                    }
                ],
            },
        )

    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    contexts = [e for e in events if e["type"] == "turn.context"]
    assert contexts, "应当有轮次上下文"
    compactions = contexts[-1]["payload"].get("compactions")
    assert compactions, "最后一轮应当有压缩留痕"
    trace = compactions[-1]
    assert trace["trigger"] == "pressure"
    assert trace["dropped_count"] > 0
    assert trace["estimated_tokens_after"] < trace["estimated_tokens_before"]
    # 留痕要能说清裁掉了什么
    assert trace["dropped"][0]["role"] in ("user", "assistant")
    assert trace["dropped"][0]["estimated_tokens"] > 0
    assert any(record["role"] == "user" for record in trace["dropped"]), (
        "应当能看出哪条用户消息被裁了"
    )


async def test_hook_injected_context_is_auditable(client):
    """on_llm_pre 钩子注入的内容要进请求摘要：上下文注入是可审计的。"""
    http, harness = client
    directory = write_plugin(
        harness.root / "plugins",
        "ctx.inject",
        manifest="\n[hooks]\non_llm_pre = {}",
        code=INJECT_PLUGIN_CODE,
    )
    harness.kernel.plugins.add(load_manifest(directory / "plugin.toml"), directory)
    await harness.kernel.plugins.start("ctx.inject")

    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    request = events[0]["payload"]["request"]
    names = [block["name"] for block in request["system_blocks"]]
    assert "policy" in names
    texts = [block["text"] for block in request["system_blocks"] if block["name"] == "policy"]
    assert texts and "注入的内容" in texts[0]


async def test_event_list_returns_brief_payload(client):
    """列表接口给瘦身载荷，完整载荷留给按轮回放；请求留痕两边都已是引用形式。"""
    http, harness = client
    long_text = "答" * 400
    harness.fake_llm.script = [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text=long_text),
        StreamEvent(type="usage", usage=Usage(input_tokens=7, output_tokens=3)),
        StreamEvent(type="end", finish_reason="stop"),
    ]
    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    turn_id = parse_sse(response.content)[0]["data"]["generation_id"]

    listed = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    full = (await http.get(f"/api/v1/sessions/{session['id']}/turns/{turn_id}")).json()["events"]

    # 正文类载荷仍然「列表瘦身、按轮全量」：assistant.stream 的文本在列表里被截断。
    listed_stream = json.dumps(
        next(e for e in listed if e["type"] == "assistant.stream")["payload"], ensure_ascii=False
    )
    full_stream = json.dumps(
        next(e for e in full if e["type"] == "assistant.stream")["payload"], ensure_ascii=False
    )
    assert len(listed_stream) < len(full_stream)
    assert long_text not in listed_stream
    assert long_text in full_stream

    # 请求留痕两边是同一份引用：不再有「列表截断、回合完整」的差别。
    listed_request = next(e for e in listed if e["type"] == "turn.context")["payload"]["request"]
    full_request = next(e for e in full if e["type"] == "turn.context")["payload"]["request"]
    assert listed_request["items"] == full_request["items"]
    assert "parts" not in listed_request["items"][-1]


async def test_catalog_lists_vendors_and_models(client):
    """模型目录：按厂商分组，带功能分类与免费标记。"""
    http, _ = client
    response = await http.get("/api/v1/catalog")
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body["vendors"], list)
    for vendor in body["vendors"]:
        assert "provider" in vendor
        assert "name" in vendor
        assert isinstance(vendor["models"], list)
        for model in vendor["models"]:
            assert model["key"] == f"{vendor['provider']}/{model['id']}"
            assert model["category_label"]
            assert model["free"] in (True, False, None)


async def test_catalog_reload_endpoint(client):
    http, _ = client
    response = await http.post("/api/v1/catalog/reload")
    assert response.status_code == 200
    assert "vendors" in response.json()


async def test_models_reload_picks_up_new_registry(client):
    """改了 models.yaml 之后重载，别名立刻生效，不必重启网关。"""
    http, harness = client
    path = harness.kernel.config.models_file
    assert path is not None
    path.write_text(
        "models:\n"
        "  fresh:\n"
        "    - { provider: fake, model: fresh-model, priority: 1 }\n"
        "routing:\n"
        "  default: fresh\n",
        encoding="utf-8",
    )

    response = await http.post("/api/v1/models/reload")
    assert response.status_code == 200
    body = response.json()
    assert "fresh" in body["aliases"]
    assert body["default"] == "fresh"

    # 注册表已经换成新的，再拉一次确认
    response = await http.get("/api/v1/models")
    assert "fresh" in response.json()["aliases"]


async def test_plugin_reload_endpoint(client):
    """重载插件：改完密钥不用重启网关，重载一次即可生效。"""
    http, _ = client
    response = await http.post("/api/v1/plugins/stream.sse/reload")
    assert response.status_code == 200
    info = response.json()
    assert info["id"] == "stream.sse"
    assert info["state"] == "active"


async def test_health_and_models(client):
    http, _ = client
    response = await http.get("/api/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert isinstance(body["version"], str) and body["version"]
    assert body["plugins"]["active"] >= 2
    assert body["plugins"]["failed"] == 0

    response = await http.get("/api/v1/models")
    assert response.status_code == 200
    body = response.json()
    assert "smart" in body["aliases"]
    assert body["aliases"]["smart"][0]["provider"] == "fake"
    assert body["routing"]["default"] == "smart"
    assert body["default"] == "smart"


async def test_sessions_crud_and_cursor_pagination(client):
    http, _ = client
    response = await http.post("/api/v1/sessions", json={"title": "第一条", "model": "smart"})
    assert response.status_code == 201
    first = response.json()
    assert first["title"] == "第一条"
    assert first["model"] == "smart"
    assert first["message_count"] == 0
    assert first["id"] and first["created_at"] and first["updated_at"]

    second = (await http.post("/api/v1/sessions", json={})).json()
    assert second["title"] == ""
    assert second["model"] is None

    response = await http.get("/api/v1/sessions", params={"limit": 1})
    page = response.json()
    assert len(page["items"]) == 1
    assert page["next_cursor"]

    response = await http.get(
        "/api/v1/sessions", params={"limit": 1, "cursor": page["next_cursor"]}
    )
    page2 = response.json()
    assert len(page2["items"]) == 1
    assert page2["items"][0]["id"] != page["items"][0]["id"]
    assert {first["id"], second["id"]} == {page["items"][0]["id"], page2["items"][0]["id"]}

    response = await http.patch(f"/api/v1/sessions/{first['id']}", json={"title": "改过"})
    assert response.status_code == 200
    assert response.json()["title"] == "改过"
    assert response.json()["id"] == first["id"]

    response = await http.delete(f"/api/v1/sessions/{first['id']}")
    assert response.status_code == 204
    assert (await http.get(f"/api/v1/sessions/{first['id']}")).status_code == 404


async def test_openapi_schema_is_generated(client):
    http, _ = client
    response = await http.get("/api/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    assert "/api/v1/chat/stream" in paths
    assert "/api/v1/sessions" in paths
    assert "/api/v1/sessions/{session_id}/messages" in paths
    assert "/api/v1/models" in paths
    assert "/api/v1/plugins" in paths


async def test_chat_stream_emits_sse_frames(client):
    http, _ = client
    response = await http.post("/api/v1/chat/stream", json={"items": USER_ITEMS})
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/event-stream"
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["x-portico-request-id"]

    frames = parse_sse(response.content)
    events = [frame["event"] for frame in frames]
    assert events[0] == "session.started"
    assert "text.delta" in events
    assert "usage" in events
    assert events[-1] == "done"

    started = frames[0]["data"]
    assert started["session_id"]
    assert started["message_id"]
    assert started["alias"] == "smart"
    assert started["provider"] == "fake"

    delta = next(frame for frame in frames if frame["event"] == "text.delta")
    assert delta["data"]["text"] == "你好"

    usage = next(frame for frame in frames if frame["event"] == "usage")
    assert usage["data"]["input_tokens"] == 10
    assert usage["data"]["output_tokens"] == 2

    done = frames[-1]["data"]
    assert done["finish_reason"] == "stop"
    assert done["message_id"] == started["message_id"]

    ids = [frame["id"] for frame in frames]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


async def test_chat_stream_persists_user_and_assistant_messages(client):
    http, _ = client
    response = await http.post("/api/v1/chat/stream", json={"items": USER_ITEMS})
    frames = parse_sse(response.content)
    session_id = frames[0]["data"]["session_id"]

    response = await http.get(f"/api/v1/sessions/{session_id}/messages")
    assert response.status_code == 200
    body = response.json()
    assert body["next_cursor"] is None
    assert len(body["items"]) == 2

    user, assistant = body["items"]
    assert user["role"] == "user"
    assert user["content"][0]["text"] == "你好"
    assert user["parent_id"] is None
    assert assistant["role"] == "assistant"
    assert assistant["parent_id"] == user["id"]
    assert assistant["content"][0]["text"] == "你好"
    assert assistant["usage"]["input_tokens"] == 10
    assert assistant["usage"]["output_tokens"] == 2
    assert assistant["status"] == "completed"

    session = (await http.get(f"/api/v1/sessions/{session_id}")).json()
    assert session["message_count"] == 2


async def test_chat_stream_persists_messages_for_existing_session(client):
    http, _ = client
    session_id = (await http.post("/api/v1/sessions", json={"title": "既有会话"})).json()["id"]
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session_id, "items": USER_ITEMS}
    )
    assert response.status_code == 200
    frames = parse_sse(response.content)
    assert frames[0]["data"]["session_id"] == session_id

    body = (await http.get(f"/api/v1/sessions/{session_id}/messages")).json()
    assert [item["role"] for item in body["items"]] == ["user", "assistant"]
    assert body["items"][1]["parent_id"] == body["items"][0]["id"]


class HeldLLM(FakeLLMProvider):
    """吐两段后挂住，直到测试放手：用来验证「断连只 detach，不取消」。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(type="text.delta", index=0, text="开始")
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        yield StreamEvent(type="usage", usage=Usage(input_tokens=3, output_tokens=1))
        yield StreamEvent(type="end", finish_reason="stop")


async def test_client_disconnect_detaches_and_upstream_continues(make_harness):
    harness = make_harness()
    held = HeldLLM()
    harness.fake_llm = held
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=DisconnectAfter(app, after=1))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            response = await http.post("/api/v1/chat/stream", json={"items": USER_ITEMS})
            assert response.status_code == 200
            # 客户端只读到前面一两帧就断开，但生成继续
            truncated = parse_sse(response.content)
            assert 1 <= len(truncated) <= 3
            await asyncio.wait_for(held.started.wait(), timeout=10)

            session_id = (await http.get("/api/v1/sessions")).json()["items"][0]["id"]
            status = (await http.get(f"/api/v1/sessions/{session_id}/status")).json()
            assert status["running"] is True
            assert status["detached"] is True
            assert status["request_id"]
            assert status["running_generation_id"] == f"{session_id}:{status['request_id']}"
            assert isinstance(status["running_turn_start_seq"], int)
            assert held.cancelled is False
            # 掉线后只落盘：编码器不再为这一轮保留可回放的帧。
            encoder = harness.kernel.capabilities.get("stream_encoder")
            await asyncio.sleep(0.05)
            assert encoder.replay(status["running_generation_id"], 0) is None

            # 放行后这一轮正常跑完：断连不等于取消，助手消息是 completed。
            held.release.set()
            assistant = None
            for _ in range(200):
                items = (
                    await http.get(f"/api/v1/sessions/{session_id}/messages")
                ).json()["items"]
                assistant = next((i for i in items if i["role"] == "assistant"), None)
                if assistant is not None and assistant["status"] == "completed":
                    break
                await asyncio.sleep(0.02)
            assert assistant is not None
            assert assistant["status"] == "completed"
            assert held.cancelled is False
            for _ in range(100):
                status = (await http.get(f"/api/v1/sessions/{session_id}/status")).json()
                if status["running"] is False:
                    break
                await asyncio.sleep(0.02)
            assert status["running"] is False
    await harness.stop()


async def test_trajectory_events_are_visible_while_running(make_harness):
    """turn/step 轨迹事件不再等轮末：生成中就能从 /events 查到。"""
    harness = make_harness()
    held = HeldLLM()
    harness.fake_llm = held
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            session_id = (await http.post("/api/v1/sessions", json={})).json()["id"]
            task = asyncio.create_task(
                http.post(
                    "/api/v1/chat/stream",
                    json={"session_id": session_id, "items": USER_ITEMS},
                )
            )
            await asyncio.wait_for(held.started.wait(), timeout=10)

            events = (await http.get(f"/api/v1/sessions/{session_id}/events")).json()["items"]
            types = [event["type"] for event in events]
            assert "turn.start" in types
            assert "step.start" in types

            held.release.set()
            response = await task
            assert response.status_code == 200
    await harness.stop()


async def test_resume_replays_buffered_frames(client):
    http, _ = client
    response = await http.post("/api/v1/chat/stream", json={"items": USER_ITEMS})
    frames = parse_sse(response.content)
    session_id = frames[0]["data"]["session_id"]
    request_id = response.headers["x-portico-request-id"]
    generation_id = f"{session_id}:{request_id}"

    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "resume": True,
            "generation_id": generation_id,
            "last_event_id": 1,
        },
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/event-stream"
    replayed = parse_sse(response.content)
    assert [frame["id"] for frame in replayed] == [
        frame["id"] for frame in frames if frame["id"] > 1
    ]

    # 也支持 Last-Event-ID 请求头
    response = await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session_id, "resume": True, "generation_id": generation_id},
        headers={"Last-Event-ID": "2"},
    )
    replayed = parse_sse(response.content)
    assert [frame["id"] for frame in replayed] == [
        frame["id"] for frame in frames if frame["id"] > 2
    ]


async def test_resume_with_expired_buffer_reports_stream_expired(client):
    http, _ = client
    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": "sess_unknown",
            "resume": True,
            "generation_id": "unknown-generation",
            "last_event_id": 3,
        },
    )
    assert response.status_code == 404  # 未知会话先被拦下

    session_id = (await http.post("/api/v1/sessions", json={})).json()["id"]
    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "resume": True,
            "generation_id": "unknown-generation",
            "last_event_id": 3,
        },
    )
    assert response.status_code == 200
    frames = parse_sse(response.content)
    assert len(frames) == 1
    assert frames[0]["event"] == "error"
    assert frames[0]["data"]["code"] == "stream_expired"
    assert frames[0]["data"]["retryable"] is False
    assert frames[0]["data"]["message"]


async def test_resume_attaches_to_running_turn(make_harness):
    """续传不是一次性快照：生成还在跑时接回活流，能一直读到 done。"""
    harness = make_harness()
    held = HeldLLM()
    harness.fake_llm = held
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            session_id = (await http.post("/api/v1/sessions", json={})).json()["id"]

            async def first() -> bytes:
                response = await http.post(
                    "/api/v1/chat/stream",
                    json={"session_id": session_id, "items": USER_ITEMS},
                )
                return response.content

            first_task = asyncio.create_task(first())
            await asyncio.wait_for(held.started.wait(), timeout=10)
            status = (await http.get(f"/api/v1/sessions/{session_id}/status")).json()
            assert status["running"] is True
            generation_id = status["running_generation_id"]

            async def resumed() -> bytes:
                response = await http.post(
                    "/api/v1/chat/stream",
                    json={
                        "session_id": session_id,
                        "resume": True,
                        "generation_id": generation_id,
                        "last_event_id": 1,
                    },
                )
                return response.content

            resume_task = asyncio.create_task(resumed())
            await asyncio.sleep(0.1)  # 让它接上活流
            held.release.set()
            first_frames = parse_sse(await first_task)
            resumed_frames = parse_sse(await resume_task)

            assert first_frames[-1]["event"] == "done"
            assert resumed_frames[-1]["event"] == "done"
            # 接回的是同一代的帧：id 从 last_event_id 之后连续，不是重新从 1 开始。
            ids = [frame["id"] for frame in resumed_frames]
            assert ids[0] > 1
            assert ids == sorted(ids)
    await harness.stop()


async def test_startup_reconcile_marks_interrupted_turn(make_harness):
    """进程重启丢掉的那一轮：补 assistant(interrupted) 与 turn.end，能查账。"""
    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            session_id = (await http.post("/api/v1/sessions", json={})).json()["id"]
            turn_id = f"{session_id}:req_crashed"
            plugin = harness.kernel.plugins.get("api.v1").instance
            plugin.store.add_message(
                session_id=session_id,
                role="user",
                content=[{"type": "text", "text": "做到一半"}],
                status="completed",
                turn_id=turn_id,
            )
            # 模拟崩溃：只有 turn.context 与增量事件，没有轮末轨迹（turn.end）。
            plugin.store.append_event(
                session_id=session_id,
                turn_id=turn_id,
                seq=0,
                type="turn.context",
                payload={"session_id": session_id, "turn_id": turn_id},
            )
            plugin.store.append_event(
                session_id=session_id,
                turn_id=turn_id,
                seq=1,
                type="text.delta",
                payload={"type": "text.delta", "seq": 1, "text": "半句话"},
            )
            for call_id, name, started in (
                ("call_started", "bash", True),
                ("call_not_started", "read", False),
            ):
                plugin.store.add_item(
                    session_id=session_id,
                    item_type="function_call",
                    role="assistant",
                    content=[],
                    meta={"call_id": call_id, "name": name, "arguments": {}},
                    status="completed",
                    turn_id=turn_id,
                )
                if started:
                    plugin.store.append_event(
                        session_id=session_id,
                        turn_id=turn_id,
                        seq=2,
                        type="tool.start",
                        payload={
                            "type": "tool.start",
                            "call_id": call_id,
                            "name": name,
                            "status": "running",
                        },
                    )

            await harness.kernel.reload_plugin("api.v1")

            items = (await http.get(f"/api/v1/sessions/{session_id}/messages")).json()["items"]
            assistant = [
                item
                for item in items
                if item["role"] == "assistant" and item["item_type"] == "message"
            ]
            assert len(assistant) == 1
            assert assistant[0]["status"] == "interrupted"
            assert "服务端重启" in assistant[0]["content"][0]["text"]
            tools = [item for item in items if item["role"] == "tool"]
            assert len(tools) == 2
            by_call = {item["meta"]["call_id"]: item for item in tools}
            assert by_call["call_started"]["meta"]["reason"] == "tool_outcome_unknown"
            assert "结果未知" in by_call["call_started"]["content"][0]["text"]
            assert by_call["call_not_started"]["meta"]["reason"] == "tool_not_started"
            assert "还没有开始执行" in by_call["call_not_started"]["content"][0]["text"]
            # 对账补的条目也带结构化错误（判据 11）：以前这里没有 vendor，
            # 界面按 `vendor.status ?? 'ok'` 会把它显示成「已完成」。
            assert by_call["call_started"]["meta"]["vendor"]["status"] == "error"
            assert by_call["call_started"]["meta"]["vendor"]["error"]["code"] == "ABORTED"
            assert by_call["call_not_started"]["meta"]["vendor"]["error"]["code"] == (
                "ABORTED_BEFORE_DISPATCH"
            )

            turn = (await http.get(f"/api/v1/sessions/{session_id}/turns/{turn_id}")).json()
            ends = [event for event in turn["events"] if event["type"] == "turn.end"]
            assert ends and ends[-1]["payload"]["status"] == "interrupted"
            assert ends[-1]["payload"]["reason"] == "startup_reconcile"
            assert any(
                event["type"] == "tool_result" and event["payload"]["call_id"] == "call_started"
                for event in turn["events"]
            )
    await harness.stop()


async def test_startup_reconcile_clears_stale_writer_lease(make_harness):
    """上一进程被 SIGKILL 留下的写者租约不能挡住启动对账。

    自部署重启会打满 systemd 的 TimeoutStopSec 直接 SIGKILL，停机收口没机会
    跑，`session_writers` 会留一行到 30 分钟租约过期。对账自己也要写库；不先
    释放这行，`_close_open_turn` 会被 WriterConflict 拒绝，会话就一直带着
    「上一轮还在跑」的假状态，收件箱派发也会跟着失败。
    """

    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            session_id = (await http.post("/api/v1/sessions", json={})).json()["id"]
            turn_id = f"{session_id}:req_crashed"
            plugin = harness.kernel.plugins.get("api.v1").instance
            plugin.store.add_message(
                session_id=session_id,
                role="user",
                content=[{"type": "text", "text": "做到一半"}],
                status="completed",
                turn_id=turn_id,
            )
            plugin.store.append_event(
                session_id=session_id,
                turn_id=turn_id,
                seq=0,
                type="turn.context",
                payload={"session_id": session_id, "turn_id": turn_id},
            )
            now = datetime.now(UTC)
            with plugin.store.connection() as conn:
                conn.execute(
                    "INSERT INTO session_writers"
                    " (session_id, owner, acquired_at, expires_at)"
                    " VALUES (?, ?, ?, ?)",
                    (
                        session_id,
                        "dead-process",
                        now.isoformat(),
                        (now + timedelta(minutes=30)).isoformat(),
                    ),
                )
            assert plugin.store.log.current_writer(session_id) == "dead-process"

            await harness.kernel.reload_plugin("api.v1")
            plugin = harness.kernel.plugins.get("api.v1").instance

            assert plugin.store.log.current_writer(session_id) is None
            turn = (await http.get(f"/api/v1/sessions/{session_id}/turns/{turn_id}")).json()
            ends = [event for event in turn["events"] if event["type"] == "turn.end"]
            assert ends and ends[-1]["payload"]["reason"] == "startup_reconcile"
    await harness.stop()


async def test_startup_dispatches_queued_inbox(make_harness):
    """重启前已经排队、但没派发的消息，启动后要自己跑起来。"""

    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            session_id = (await http.post("/api/v1/sessions", json={})).json()["id"]
            plugin = harness.kernel.plugins.get("api.v1").instance
            # 模拟 SIGKILL：条目已入队，但没有人 kick。
            plugin.inbox.enqueue(session_id, target="next_turn", text="重启前排队")

            await harness.kernel.reload_plugin("api.v1")

            inbox: list[dict[str, Any]] = [{"state": "queued"}]
            status: dict[str, Any] = {"running": True}
            for _ in range(300):
                inbox = (await http.get(f"/api/v1/sessions/{session_id}/inbox")).json()["items"]
                status = (await http.get(f"/api/v1/sessions/{session_id}/status")).json()
                if not inbox and not status["running"]:
                    break
                await asyncio.sleep(0.02)
            assert inbox == []
            assert status["running"] is False
            items = (await http.get(f"/api/v1/sessions/{session_id}/messages")).json()["items"]
            texts = [
                part.get("text", "")
                for item in items
                for part in (item.get("content") or [])
            ]
            assert any("重启前排队" in text for text in texts)
    await harness.stop()


async def test_inbox_dispatch_retries_after_transient_failure(make_harness):
    """派发失败一次不能把队列永久留在原地：退避后要重试。"""

    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            session_id = (await http.post("/api/v1/sessions", json={})).json()["id"]
            plugin = harness.kernel.plugins.get("api.v1").instance
            plugin._runner.RETRY_DELAYS = (0.0,)
            original = plugin._run_inbox_turn
            attempts = {"n": 0}

            async def flaky(session_id_: str, claim: Any) -> None:
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise RuntimeError("writer conflict (transient)")
                await original(session_id_, claim)

            plugin._run_inbox_turn = flaky
            response = await http.post(
                f"/api/v1/sessions/{session_id}/inbox", json={"text": "重试一次"}
            )
            assert response.status_code == 201

            inbox: list[dict[str, Any]] = [{"state": "queued"}]
            status: dict[str, Any] = {"running": True}
            for _ in range(300):
                inbox = (await http.get(f"/api/v1/sessions/{session_id}/inbox")).json()["items"]
                status = (await http.get(f"/api/v1/sessions/{session_id}/status")).json()
                if attempts["n"] >= 2 and not inbox and not status["running"]:
                    break
                await asyncio.sleep(0.02)
            assert attempts["n"] >= 2
            assert inbox == []
            items = (await http.get(f"/api/v1/sessions/{session_id}/messages")).json()["items"]
            texts = [
                part.get("text", "")
                for item in items
                for part in (item.get("content") or [])
            ]
            assert any("重试一次" in text for text in texts)
    await harness.stop()


async def test_auto_resume_enqueues_continuation_after_restart(make_harness):
    """auto_resume=resume：重启后不重放半截流，而是排一条续跑消息开新轮。"""
    harness = make_harness()
    harness.kernel.config.agent.auto_resume = "resume"
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            session_id = (await http.post("/api/v1/sessions", json={})).json()["id"]
            turn_id = f"{session_id}:req_restart"
            plugin = harness.kernel.plugins.get("api.v1").instance
            plugin.store.add_message(
                session_id=session_id,
                role="user",
                content=[{"type": "text", "text": "做到一半"}],
                status="completed",
                turn_id=turn_id,
            )
            plugin.store.append_event(
                session_id=session_id,
                turn_id=turn_id,
                seq=0,
                type="turn.context",
                payload={"session_id": session_id, "turn_id": turn_id},
            )
            plugin.store.set_resume_marker(
                session_id=session_id, turn_id=turn_id, title="重启"
            )
            plugin.store.set_meta("settled", "1")

            await harness.kernel.reload_plugin("api.v1")

            items: list[dict[str, Any]] = []
            texts: list[str] = []
            for _ in range(750):
                items = (
                    await http.get(f"/api/v1/sessions/{session_id}/messages")
                ).json()["items"]
                texts = [
                    "".join(
                        str(part.get("text") or "") for part in item.get("content") or []
                    )
                    for item in items
                ]
                if any("服务端在上一轮执行中被重启" in text for text in texts) and any(
                    item["role"] == "assistant" and "你好" in text
                    for item, text in zip(items, texts, strict=False)
                ):
                    break
                await asyncio.sleep(0.02)
            texts = [
                "".join(str(part.get("text") or "") for part in item.get("content") or [])
                for item in items
            ]
            assert any("服务端在上一轮执行中被重启" in text for text in texts)
            assert any(
                item["role"] == "user" and "不要重复" in text
                for item, text in zip(items, texts, strict=False)
            )
            assert any(
                item["role"] == "assistant" and "你好" in text
                for item, text in zip(items, texts, strict=False)
            )
    await harness.stop()


async def test_auto_resume_ask_card_and_decide(make_harness):
    """ask 策略：先出恢复卡，用户点继续后才排续跑消息。"""
    harness = make_harness()
    harness.kernel.config.agent.auto_resume = "ask"
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            session_id = (await http.post("/api/v1/sessions", json={})).json()["id"]
            turn_id = f"{session_id}:req_ask"
            plugin = harness.kernel.plugins.get("api.v1").instance
            plugin.store.add_message(
                session_id=session_id,
                role="user",
                content=[{"type": "text", "text": "做到一半"}],
                status="completed",
                turn_id=turn_id,
            )
            plugin.store.append_event(
                session_id=session_id,
                turn_id=turn_id,
                seq=0,
                type="turn.context",
                payload={"session_id": session_id, "turn_id": turn_id},
            )
            plugin.store.set_resume_marker(session_id=session_id, turn_id=turn_id, title="等确认")
            plugin.store.set_meta("settled", "1")

            await harness.kernel.reload_plugin("api.v1")
            card = (await http.get("/api/v1/auto-resume")).json()
            assert card["items"][0]["status"] == "awaiting-decision"
            assert card["items"][0]["title"] == "等确认"

            decided = (
                await http.post(
                    "/api/v1/auto-resume/decide",
                    json={"resume": [session_id], "dismiss": []},
                )
            ).json()
            assert decided["items"][0]["status"] in ("queued", "resuming", "resumed")

            for _ in range(300):
                items = (
                    await http.get(f"/api/v1/sessions/{session_id}/messages")
                ).json()["items"]
                if any(
                    "服务端在上一轮执行中被重启"
                    in "".join(
                        str(part.get("text") or "") for part in item.get("content") or []
                    )
                    for item in items
                ):
                    break
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("用户点继续后没有排续跑消息")
    await harness.stop()


async def test_resume_marker_is_removed_after_normal_turn(client):
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    plugin = harness.kernel.plugins.get("api.v1").instance
    assert plugin.store.list_resume_markers() == []


async def test_auto_resume_off_forgets_markers(make_harness):
    harness = make_harness()
    harness.kernel.config.agent.auto_resume = "off"
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            session_id = (await http.post("/api/v1/sessions", json={})).json()["id"]
            turn_id = f"{session_id}:req_off"
            plugin = harness.kernel.plugins.get("api.v1").instance
            plugin.store.set_resume_marker(session_id=session_id, turn_id=turn_id, title="忽略")
            plugin.store.set_meta("settled", "1")
            await harness.kernel.reload_plugin("api.v1")

            plugin = harness.kernel.plugins.get("api.v1").instance
            assert plugin.store.list_resume_markers() == []
            card = (await http.get("/api/v1/auto-resume")).json()
            assert card["items"] == []
    await harness.stop()


async def test_busy_session_queues_second_request(client):
    """同一会话的第二次请求不再 409：进收件箱，由网关在本轮结束后派发。"""
    http, harness = client
    harness.fake_llm.delay = 0.02
    session_id = (await http.post("/api/v1/sessions", json={"title": "并发"})).json()["id"]
    payload = {"session_id": session_id, "items": USER_ITEMS}

    first, second = await asyncio.gather(
        http.post("/api/v1/chat/stream", json=payload),
        http.post("/api/v1/chat/stream", json=payload),
    )
    for response in (first, second):
        assert response.status_code == 200
    first_frames = parse_sse(first.content)
    second_frames = parse_sse(second.content)
    assert [frame["event"] for frame in first_frames][-1] == "done"
    assert [frame["event"] for frame in second_frames][-1] == "done"
    assert all(frame["event"] != "error" for frame in first_frames + second_frames)
    assert any(frame["event"] == "queued" for frame in second_frames)
    queued = next(frame for frame in second_frames if frame["event"] == "queued")
    assert queued["data"]["session_id"] == session_id

    # 收件箱里的那条由网关自己跑完，队列清空、状态归位。
    for _ in range(200):
        inbox = (await http.get(f"/api/v1/sessions/{session_id}/inbox")).json()["items"]
        status = (await http.get(f"/api/v1/sessions/{session_id}/status")).json()
        if not inbox and not status["running"]:
            break
        await asyncio.sleep(0.02)
    assert inbox == []
    assert status["running"] is False


async def test_unknown_session_returns_standard_error_body(client):
    http, _ = client
    response = await http.get("/api/v1/sessions/sess_missing")
    assert response.status_code == 404
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == "not_found"
    assert body["error"]["message"]
    assert body["error"]["request_id"]

    response = await http.get("/api/v1/sessions/sess_missing/messages")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"

    response = await http.post("/api/v1/chat/stream", json={"session_id": "sess_missing"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_invalid_cursor_returns_400(client):
    http, _ = client
    response = await http.get("/api/v1/sessions", params={"cursor": "not-a-cursor"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


async def test_plugins_enable_disable_and_conflict(make_harness, tmp_path):
    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        dependent_dir = write_plugin(
            tmp_path / "extra",
            "demo.dependent",
            manifest='depends = ["stream.sse"]',
            code=DEPENDENT_CODE,
        )
        await harness.load(dependent_dir)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            response = await http.get("/api/v1/plugins")
            assert response.status_code == 200
            items = response.json()["items"]
            ids = {item["id"] for item in items}
            assert {"api.v1", "stream.sse", "demo.dependent"} <= ids

            # 被依赖的插件不能直接停用
            response = await http.post("/api/v1/plugins/stream.sse/disable")
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "conflict"

            # force 停用：级联停用依赖方
            response = await http.post("/api/v1/plugins/stream.sse/disable", params={"force": "true"})
            assert response.status_code == 200
            assert response.json()["state"] == "disabled"

            # 重新启用
            response = await http.post("/api/v1/plugins/stream.sse/enable")
            assert response.status_code == 200
            assert response.json()["state"] == "active"

            # 未知插件
            response = await http.post("/api/v1/plugins/nope/enable")
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "not_found"
    await harness.stop()


async def test_usage_without_meter_returns_501(client):
    http, harness = client
    harness.kernel.capabilities.revoke_plugin("harness.meter")
    response = await http.get("/api/v1/usage")
    assert response.status_code == 501
    assert response.json()["error"]["code"] == "not_implemented"


async def test_usage_with_meter_summary(client):
    http, harness = client
    fake = FakeMeter()
    harness.provide("meter", fake, plugin_id="harness.fake_meter", priority=2000)

    response = await http.get("/api/v1/usage", params={"group_by": "model"})
    assert response.status_code == 200
    body = response.json()
    assert body["items"][0]["model"] == "fake-model"
    assert body["totals"]["requests"] == 2
    assert fake.calls == [{"since": None, "until": None, "group_by": "model"}]


async def test_usage_falls_back_to_meter_query(client):
    http, harness = client
    await harness.meter.record(
        {
            "alias": "smart",
            "provider": "fake",
            "model": "fake-model",
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "cost_usd": 0.001,
            "status": "completed",
        }
    )
    response = await http.get("/api/v1/usage")
    assert response.status_code == 200
    body = response.json()
    assert body["items"][0]["model"] == "fake-model"
    assert body["items"][0]["requests"] == 1
    assert body["items"][0]["input_tokens"] == 10
    assert body["totals"]["requests"] == 1
    assert body["totals"]["cost_usd"] == pytest.approx(0.001)


async def test_disabling_api_v1_unmounts_routes_but_keeps_the_app_alive(client):
    http, harness = client
    response = await http.post("/api/v1/plugins/api.v1/disable")
    assert response.status_code == 200
    assert response.json()["state"] == "disabled"

    # 路由已卸载，但内核与其它插件不受影响
    assert (await http.get("/api/v1/health")).status_code == 404
    healthz = await http.get("/healthz")
    assert healthz.status_code == 200
    assert healthz.json()["status"] == "ok"

    # 插件停用后自己的入口就没了，只能由内核重新启用
    info = await harness.kernel.enable_plugin("api.v1")
    assert info["state"] == "active"
    assert (await http.get("/api/v1/health")).status_code == 200


async def test_chat_stream_without_stream_encoder_returns_503(client):
    http, _ = client
    response = await http.post("/api/v1/plugins/stream.sse/disable")
    assert response.status_code == 200

    response = await http.post("/api/v1/chat/stream", json={"items": USER_ITEMS})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "capability_not_found"


async def test_idempotency_key_is_accepted(client):
    http, _ = client
    response = await http.post(
        "/api/v1/sessions",
        json={"title": "带幂等键"},
        headers={"Idempotency-Key": "abc-123"},
    )
    assert response.status_code == 201
    assert response.json()["title"] == "带幂等键"


class GroupsMeter:
    """与 meter.sqlite 一致的 summary 形状：groups[{key, ...}] + totals。"""

    def __init__(self) -> None:
        self.records: list[Any] = []

    async def record(self, usage: Any) -> None:
        self.records.append(usage)

    async def query(self, **filters: Any) -> list[dict[str, Any]]:
        return []

    async def summary(
        self, since: str | None = None, until: str | None = None, group_by: str = "model"
    ) -> dict[str, Any]:
        return {
            "group_by": group_by,
            "filters": {"since": since, "until": until},
            "totals": {"requests": 1, "input_tokens": 10, "output_tokens": 2, "cost_usd": 0.0},
            "groups": [
                {
                    "key": "fake-model",
                    "requests": 1,
                    "input_tokens": 10,
                    "output_tokens": 2,
                    "cached_tokens": 0,
                    "cost_usd": 0.0,
                    "errors": 0,
                    "avg_ttft_ms": 0.0,
                }
            ],
        }


async def test_usage_maps_meter_groups_to_items(client):
    """回归：meter 能力的 summary 返回 groups 时，接口必须映射成 items（曾因此返回空列表）。"""
    http, harness = client
    harness.provide("meter", GroupsMeter(), plugin_id="harness.groups_meter", priority=2000)

    response = await http.get("/api/v1/usage", params={"group_by": "model"})
    assert response.status_code == 200
    body = response.json()
    assert body["items"] == [
        {
            "model": "fake-model",
            "requests": 1,
            "input_tokens": 10,
            "output_tokens": 2,
            "cached_tokens": 0,
            "cost_usd": 0.0,
            "errors": 0,
            "avg_ttft_ms": 0.0,
        }
    ]
    assert body["totals"]["requests"] == 1


async def test_messages_default_returns_latest_page(client):
    """默认返回最新一页：会话超过一页时不能停在最老的一页（历史里看不到本轮回答）。"""
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    for index in range(5):
        await http.post(
            "/api/v1/chat/stream",
            json={
                "session_id": session["id"],
                "items": [
                    {"type": "message", "role": "user", "content": [{"type": "text", "text": f"第{index}问"}]}
                ],
            },
        )

    latest = (await http.get(f"/api/v1/sessions/{session['id']}/messages", params={"limit": 4})).json()
    assert [item["content"][0]["text"] for item in latest["items"] if item["role"] == "user"] == [
        "第3问",
        "第4问",
    ]
    assert latest["next_cursor"]

    older = (
        await http.get(
            f"/api/v1/sessions/{session['id']}/messages",
            params={"limit": 4, "before": latest["next_cursor"]},
        )
    ).json()
    assert [item["content"][0]["text"] for item in older["items"] if item["role"] == "user"] == [
        "第1问",
        "第2问",
    ]

    oldest = (
        await http.get(
            f"/api/v1/sessions/{session['id']}/messages",
            params={"limit": 4, "before": older["next_cursor"]},
        )
    ).json()
    assert [item["content"][0]["text"] for item in oldest["items"] if item["role"] == "user"] == [
        "第0问",
    ]
    assert oldest["next_cursor"] is None


async def test_turn_index_covers_whole_session(client):
    """轮次索引来自整会话：即使消息只取最新一页，编号与列表也不该丢前面的轮次。"""
    http, _ = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    for index in range(3):
        await http.post(
            "/api/v1/chat/stream",
            json={
                "session_id": session["id"],
                "items": [
                    {"type": "message", "role": "user", "content": [{"type": "text", "text": f"第{index}问"}]}
                ],
            },
        )

    turns = (await http.get(f"/api/v1/sessions/{session['id']}/turns")).json()["items"]
    assert [item["index"] for item in turns] == [1, 2, 3]
    assert [item["first_user_text"] for item in turns] == ["第0问", "第1问", "第2问"]
    assert all(item["status"] == "completed" for item in turns)
    assert all(item["message_count"] == 2 for item in turns)

    # 最新一页即使只够一轮，索引仍然是 3 条、序号从 1 开始连续
    latest = (await http.get(f"/api/v1/sessions/{session['id']}/messages", params={"limit": 2})).json()
    assert len(latest["items"]) == 2
    assert turns[-1]["turn_id"] == latest["items"][0]["turn_id"]


class QueryOnlyMeter:
    """只有 query 的计量实现：走 _aggregate_rows 的兜底聚合路径。"""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    async def record(self, usage: Any) -> None:
        return None

    async def query(self, **filters: Any) -> list[dict[str, Any]]:
        return list(self._rows)


async def test_usage_aggregates_query_rows_and_keeps_unpriced_null(client):
    """兜底聚合：没价的记录保持 null（不是 0.0），并单独计数 unpriced_requests。"""
    http, harness = client
    harness.provide(
        "meter",
        QueryOnlyMeter(
            [
                {"provider": "fake", "model": "fake-model", "usage": {"input_tokens": 10},
                 "cost_usd": 0.002},
                {"provider": "fake", "model": "fake-model", "usage": {"input_tokens": 5},
                 "cost_usd": None},
            ]
        ),
        plugin_id="harness.query_meter",
        priority=2000,
    )
    response = await http.get("/api/v1/usage", params={"group_by": "model"})
    assert response.status_code == 200
    body = response.json()
    assert body["items"][0]["cost_usd"] == pytest.approx(0.002)
    assert body["items"][0]["unpriced_requests"] == 1
    assert body["totals"]["cost_usd"] == pytest.approx(0.002)
    assert body["totals"]["unpriced_requests"] == 1


async def test_usage_totals_cost_is_null_when_nothing_is_priced(client):
    """一条都没配价时 totals.cost_usd 必须是 null，否则界面会显示成「花了 0 元」。"""
    http, harness = client
    harness.provide(
        "meter",
        QueryOnlyMeter(
            [
                {"provider": "fake", "model": "mystery", "usage": {"input_tokens": 10}},
                {"provider": "fake", "model": "mystery", "usage": {"input_tokens": 5}},
            ]
        ),
        plugin_id="harness.query_meter2",
        priority=2000,
    )
    response = await http.get("/api/v1/usage", params={"group_by": "model"})
    body = response.json()
    assert body["totals"]["cost_usd"] is None
    assert body["totals"]["unpriced_requests"] == 2
    assert body["items"][0]["cost_usd"] is None

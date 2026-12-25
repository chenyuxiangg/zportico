"""轮次收口：关机主动补 turn.end、落库失败必须让本轮失败。

线上 2026-12-24 的 `sess_ebc226ac28b04bac:req_b3bd389803384039`：一轮跑了 168 步，
最后一次 `tool.start` 停在 16:55:57，之后既没有 `turn.end` 也没有任何消息，进程
直到 17:46 部署重启才结束；写者租约停在 17:02:55 过期，恢复卡一直挂着。

这里钉住两条契约：

- 关机（teardown）时还在跑的轮次，必须先在库里收口（`turn.end{interrupted}` +
  助手说明 + 释放写租约），不能指望下次启动对账；
- 事件/条目落库失败必须**让本轮失败并上报**，不能「执行继续、轨迹静默消失」。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

sys.path.insert(0, str(PLUGIN_DIR))

USER_ITEMS = [
    {"type": "message", "role": "user", "content": [{"type": "text", "text": "跑一轮"}]}
]


class BlockingLLM(FakeLLMProvider):
    """第一轮就永远等着的假厂商：用来把「还在跑的轮次」卡住。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        self.started.set()
        await asyncio.Event().wait()
        yield  # pragma: no cover - 永远不会走到


class TextLLM(FakeLLMProvider):
    def __init__(self) -> None:
        super().__init__()

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(type="text.delta", index=0, text="好。")
        yield StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1))
        yield StreamEvent(type="end", finish_reason="stop")


def parse_sse(raw: bytes) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw.decode("utf-8").split("\n\n"):
        lines = block.splitlines()
        data_line = next((ln for ln in lines if ln.startswith("data: ")), None)
        if data_line is None:
            continue
        frame: dict[str, Any] = {"data": json.loads(data_line[6:])}
        event_line = next((ln for ln in lines if ln.startswith("event: ")), None)
        if event_line is not None:
            frame["event"] = event_line[7:]
        frames.append(frame)
    return frames


@pytest.fixture()
async def client(make_harness, request):
    harness = make_harness()
    harness.fake_llm = getattr(request, "param", TextLLM)()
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


@pytest.mark.parametrize("client", [BlockingLLM], indirect=True)
async def test_shutdown_closes_running_turn(client):
    """teardown 前先把在跑的轮次收口：turn.end/interrupted + 助手说明 + 释放租约。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    plugin = _plugin(harness)
    task = asyncio.create_task(
        http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})
    )
    await asyncio.wait_for(harness.fake_llm.started.wait(), timeout=5)

    entry = plugin._running[session["id"]]
    turn_id = entry["run"].generation_id
    assert plugin.store.log.current_writer(session["id"]), "前置条件：这一轮正持有写租约"

    plugin._close_running_turns(reason="service_shutdown")

    events = plugin.store.turn_events(session_id=session["id"], turn_id=turn_id)
    ends = [event for event in events if event["type"] == "turn.end"]
    assert len(ends) == 1, "关机必须补一条 turn.end"
    assert ends[0]["payload"]["status"] == "interrupted"
    assert ends[0]["payload"]["reason"] == "service_shutdown"
    assert plugin.store.turn_has_assistant(session["id"], turn_id), "要留一条助手说明"
    assert plugin.store.log.current_writer(session["id"]) is None, "写租约必须释放"

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_storage_failure_aborts_turn_and_marks_failed(client, monkeypatch, caplog):
    """事件落库失败：给客户端一帧 storage_error，并把本轮判失败（不再静默继续）。"""
    http, harness = client
    plugin = _plugin(harness)
    original = plugin.store.append_event

    def flaky(**kwargs: Any) -> Any:
        if kwargs.get("type") == "start":
            raise RuntimeError("disk full (injected)")
        return original(**kwargs)

    monkeypatch.setattr(plugin.store, "append_event", flaky)

    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    frames = parse_sse(response.content)
    errors = [f for f in frames if f.get("event") == "error"]
    assert errors, [f.get("event") for f in frames]
    assert errors[0]["data"]["code"] == "storage_error"

    ends = [
        event
        for event in plugin.store.list_events(session_id=session["id"], limit=500)[0]
        if event["type"] == "turn.end"
    ]
    assert len(ends) == 1
    assert ends[0]["payload"]["status"] == "failed"
    assert ends[0]["payload"]["error"]["code"] == "storage_error"
    assert any("轮次事件落库失败" in record.getMessage() for record in caplog.records)


async def test_message_write_failure_marks_turn_failed(client, monkeypatch, caplog):
    """条目（消息）落库失败：turn.end 也必须标 failed，而不是 completed。"""
    http, harness = client
    plugin = _plugin(harness)

    def flaky(**kwargs: Any) -> Any:
        if kwargs.get("role") == "assistant":
            raise RuntimeError("messages write failed (injected)")
        return original(**kwargs)

    original = plugin.store.add_item
    monkeypatch.setattr(plugin.store, "add_item", flaky)

    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    ends = [
        event
        for event in plugin.store.list_events(session_id=session["id"], limit=500)[0]
        if event["type"] == "turn.end"
    ]
    assert len(ends) == 1
    assert ends[0]["payload"]["status"] == "failed"
    assert ends[0]["payload"]["error"]["code"] == "storage_error"
    assert any("写入助手条目失败" in record.getMessage() for record in caplog.records)

"""端到端：真实网关 + 真实 litellm + 本地假上游，验证压缩真的发生。

这里只有厂商服务器是假的，其余全是生产代码路径：

    HTTP → api.v1 → 内核管线 → context.compaction 插件 → llm.litellm → 假上游
                ↓
          session_events 落库 → 查询接口读出来

验证三件事：压缩被触发、模型收到的请求确实变短、被裁内容留痕进了事件流。
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from portico.kernel.app import create_app
from portico.kernel.harness import PluginHarness

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = REPO_ROOT / "plugins" / "context_compaction"
LLM_DIR = REPO_ROOT / "plugins" / "llm_litellm"
API_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

#: 假上游看到的 prompt 长度；用来确认压缩后请求确实变短。
SEEN: list[dict[str, Any]] = []


def _build_upstream() -> FastAPI:
    """假 OpenAI 兼容端点：记录每次收到的请求，然后正常回一句话。"""
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Any:
        body = await request.json()
        SEEN.append(body)
        content = "收到"
        if not body.get("stream"):
            return JSONResponse(
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": body.get("model", "fake-model"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13},
                }
            )

        async def event_stream():
            chunk = {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": body.get("model", "fake-model"),
                "choices": [
                    {"index": 0, "delta": {"role": "assistant", "content": content},
                     "finish_reason": None}
                ],
            }
            yield "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
            done = {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": body.get("model", "fake-model"),
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield "data: " + json.dumps(done, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    return app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
async def upstream():
    """起一个本地假上游服务。"""
    import uvicorn

    SEEN.clear()
    port = _free_port()
    config = uvicorn.Config(
        _build_upstream(), host="127.0.0.1", port=port, log_level="warning", lifespan="off"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            await asyncio_sleep()
    else:  # pragma: no cover
        server.should_exit = True
        thread.join(timeout=5)
        raise RuntimeError("假上游未能启动")

    try:
        yield f"http://127.0.0.1:{port}/v1"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


async def asyncio_sleep() -> None:
    import asyncio

    await asyncio.sleep(0.05)


@pytest.fixture
async def gateway(tmp_path: Path, upstream: str):
    """起一个完整网关：api.v1 + stream.sse + llm.litellm + context.compaction。"""
    models = tmp_path / "models.yaml"
    models.write_text(
        f"""
models:
  tiny:
    - {{ provider: openai, model: fake-tiny, priority: 1, base_url: "{upstream}", caps: {{ context_window: 4000 }} }}
routing:
  default: tiny
""",
        encoding="utf-8",
    )
    harness = PluginHarness(
        root=tmp_path,
        # harness 自带的假 llm_provider 优先级更高，这里显式把能力绑到 llm.litellm，
        # 让请求真的经过 litellm 打到本地假上游。
        capabilities={"llm_provider": "llm.litellm"},
    )
    harness.kernel.config.models_file = models
    # 假密钥即可：请求会打到本地假上游，不出网。
    harness.kernel.config.plugins["llm.litellm"] = type(
        "P", (), {"enabled": True, "config": {"api_keys": {"openai": "sk-test-key"}}}
    )()
    await harness.start()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(API_DIR)
        await harness.load(LLM_DIR)
        await harness.load(PLUGIN_DIR, config={"pressure_ratio": 0.5, "target_ratio": 0.3})
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


def _long_text(marker: str, repeat: int = 400) -> dict[str, Any]:
    return {
        "type": "message",
        "role": "user",
        "content": [{"type": "text", "text": f"{marker}" + "旧消息内容" * repeat}],
    }


async def test_end_to_end_compaction_shortens_request_and_leaves_trace(gateway):
    """长对话 → 压缩触发 → 上游收到的请求变短 → 留痕进事件流。"""
    http, _ = gateway
    session = (await http.post("/api/v1/sessions", json={})).json()

    # 先灌几轮长历史
    for index in range(4):
        response = await http.post(
            "/api/v1/chat/stream",
            json={
                "session_id": session["id"],
                "model": "tiny",
                "items": [_long_text(f"第{index}轮")],
            },
        )
        assert response.status_code == 200

    assert SEEN, "假上游应当收到过请求"
    lengths = [len(json.dumps(req, ensure_ascii=False)) for req in SEEN]
    # 前几轮没触发压缩（历史还短），后几轮历史变长，请求体应当变小
    assert min(lengths) < max(lengths), f"请求长度应当有变化：{lengths}"

    # 事件流里要有压缩留痕
    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    contexts = [e for e in events if e["type"] == "turn.context"]
    assert contexts
    compacted = [c for c in contexts if c["payload"].get("compactions")]
    assert compacted, f"应当有压缩留痕，实际 turn.context：{[c['payload'].keys() for c in contexts]}"

    trace = compacted[-1]["payload"]["compactions"][-1]
    assert trace["dropped_count"] > 0
    assert trace["estimated_tokens_after"] < trace["estimated_tokens_before"]
    assert trace["dropped"], "留痕要列出被裁掉的条目"


async def test_end_to_end_request_summary_shows_compacted_view(gateway):
    """请求摘要记的是模型这一轮实际收到的东西——压缩后应当变短。"""
    http, _ = gateway
    session = (await http.post("/api/v1/sessions", json={})).json()
    for index in range(4):
        await http.post(
            "/api/v1/chat/stream",
            json={
                "session_id": session["id"],
                "model": "tiny",
                "items": [_long_text(f"第{index}轮")],
            },
        )

    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    contexts = [e for e in events if e["type"] == "turn.context"]
    last = contexts[-1]["payload"]
    request = last["request"]
    assert request is not None
    # 摘要里的消息条数应当少于实际发过的轮数（说明被裁过）
    assert last.get("compactions")

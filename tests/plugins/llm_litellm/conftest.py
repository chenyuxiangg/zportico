"""llm.litellm 插件的测试夹具。

- litellm 导入时会联网拉价格表，测试里强制走本地价格表；
- 插件目录不在 sys.path 上，这里补上，方便直接单测内部函数；
- 起一个本地假 OpenAI 兼容服务（FastAPI + uvicorn 线程）做端到端验证。
"""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "llm_litellm"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import pytest  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse, StreamingResponse  # noqa: E402
from portico_llm_litellm import Config, LiteLLMProvider  # noqa: E402

STREAM_CHUNKS: list[dict[str, Any]] = [
    {
        "id": "chatcmpl-fake-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": "你"}, "finish_reason": None}],
    },
    {
        "id": "chatcmpl-fake-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {"content": "好"}, "finish_reason": None}],
    },
    {
        "id": "chatcmpl-fake-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    },
]

USAGE_CHUNK: dict[str, Any] = {
    "id": "chatcmpl-fake-1",
    "object": "chat.completion.chunk",
    "created": 1700000000,
    "model": "gpt-4o-mini",
    "choices": [],
    "usage": {
        "prompt_tokens": 11,
        "completion_tokens": 2,
        "total_tokens": 13,
        "prompt_tokens_details": {"cached_tokens": 3},
        "completion_tokens_details": {"reasoning_tokens": 0},
    },
}

COMPLETION_BODY: dict[str, Any] = {
    "id": "chatcmpl-fake-1",
    "object": "chat.completion",
    "created": 1700000000,
    "model": "gpt-4o-mini",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "你好"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13},
}


def build_app(state: dict[str, Any]) -> FastAPI:
    """假 OpenAI 兼容服务：/v1/chat/completions 同时支持 SSE 与普通响应。"""
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Any:
        body = await request.json()
        state["requests"].append(body)
        if not body.get("stream"):
            return JSONResponse(COMPLETION_BODY)

        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))

        async def event_stream():
            for chunk in STREAM_CHUNKS:
                yield "data: " + _json(chunk) + "\n\n"
                await asyncio.sleep(0)
            if include_usage:
                yield "data: " + _json(USAGE_CHUNK) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    return app


def _json(payload: dict[str, Any]) -> str:
    import json

    return json.dumps(payload, ensure_ascii=False)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
async def fake_openai():
    """起一个本地假 OpenAI 兼容服务；测试结束后一定关掉。"""
    import uvicorn

    state: dict[str, Any] = {"requests": []}
    port = _free_port()
    config = uvicorn.Config(
        build_app(state), host="127.0.0.1", port=port, log_level="warning", lifespan="off"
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
            await asyncio.sleep(0.05)
    else:  # pragma: no cover - 只在环境异常时触发
        server.should_exit = True
        thread.join(timeout=5)
        raise RuntimeError("假 OpenAI 服务未能启动")

    try:
        yield SimpleNamespace(
            port=port,
            base_url=f"http://127.0.0.1:{port}/v1",
            state=state,
        )
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def provider() -> LiteLLMProvider:
    """直接构造适配器（不经过插件管理器），便于单测翻译与流式归一。"""
    return LiteLLMProvider(Config(timeout_s=10.0), {"openai": "sk-test-key"})

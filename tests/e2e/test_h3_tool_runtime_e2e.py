"""端到端：真实网关 + 真实 litellm + 本地假上游，验证工具真的被网关执行并回灌。

这里只有厂商服务器是假的，其余全是生产代码路径：

    HTTP → api.v1 → 内核管线 → tool.runtime → llm.litellm → 假上游
                ↓
          session_events / messages 落库 → 查询接口读出来

假上游的行为按「请求里有没有 tool 结果」决定：没有就回一次工具调用，有就正常说话。
这样工具循环跑几轮完全由网关自己的状态驱动，不依赖脚本顺序。
"""

from __future__ import annotations

import asyncio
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
API_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"
LLM_DIR = REPO_ROOT / "plugins" / "llm_litellm"
TOOL_DIR = REPO_ROOT / "plugins" / "tool_runtime"

#: 假上游看到的每个请求体；用来确认工具结果真的回灌给了模型。
SEEN: list[dict[str, Any]] = []
#: 假上游第一轮要调的工具（每个测试自己设）。
NEXT_CALL: dict[str, Any] = {"name": "echo", "arguments": {"text": "hi"}}


def _sse(chunk: dict[str, Any]) -> str:
    return "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"


def _build_upstream() -> FastAPI:
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Any:
        body = await request.json()
        SEEN.append(body)
        messages = body.get("messages") or []
        has_tool_result = any(m.get("role") == "tool" for m in messages)

        if not has_tool_result and NEXT_CALL["name"]:
            call = {
                "index": 0,
                "id": "call_e2e_1",
                "type": "function",
                "function": {
                    "name": NEXT_CALL["name"],
                    "arguments": json.dumps(NEXT_CALL["arguments"], ensure_ascii=False),
                },
            }

            async def tool_stream():
                yield _sse(
                    {
                        "id": "chatcmpl-fake",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": body.get("model", "fake-model"),
                        "choices": [{"index": 0, "delta": {"tool_calls": [call]}, "finish_reason": None}],
                    }
                )
                yield _sse(
                    {
                        "id": "chatcmpl-fake",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": body.get("model", "fake-model"),
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    }
                )
                yield "data: [DONE]\n\n"

            return StreamingResponse(tool_stream(), media_type="text/event-stream")

        content = "工具已经跑完了"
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

        async def text_stream():
            yield _sse(
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": body.get("model", "fake-model"),
                    "choices": [
                        {"index": 0, "delta": {"role": "assistant", "content": content},
                         "finish_reason": None}
                    ],
                }
            )
            yield _sse(
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": body.get("model", "fake-model"),
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
            )
            yield "data: [DONE]\n\n"

        return StreamingResponse(text_stream(), media_type="text/event-stream")

    return app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
async def upstream():
    import uvicorn

    SEEN.clear()
    NEXT_CALL.update({"name": "echo", "arguments": {"text": "hi"}})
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
            await asyncio.sleep(0.05)
    else:  # pragma: no cover
        server.should_exit = True
        thread.join(timeout=5)
        raise RuntimeError("假上游未能启动")

    try:
        yield f"http://127.0.0.1:{port}/v1"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
async def gateway(tmp_path: Path, upstream: str):
    models = tmp_path / "models.yaml"
    models.write_text(
        f"""
models:
  tiny:
    - {{ provider: openai, model: fake-tiny, priority: 1, base_url: "{upstream}", caps: {{ tools: true }} }}
routing:
  default: tiny
""",
        encoding="utf-8",
    )
    harness = PluginHarness(
        root=tmp_path,
        # harness 自带的假 llm_provider 优先级更高，显式绑到 llm.litellm，
        # 让请求真的经过 litellm 打到本地假上游。
        capabilities={"llm_provider": "llm.litellm"},
    )
    harness.kernel.config.models_file = models
    harness.kernel.config.plugins["llm.litellm"] = type(
        "P", (), {"enabled": True, "config": {"api_keys": {"openai": "sk-test-key"}}}
    )()
    await harness.start()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(API_DIR)
        await harness.load(LLM_DIR)
        await harness.load(TOOL_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


def parse_sse(raw: bytes) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw.decode("utf-8").split("\n\n"):
        if not block.strip() or block.lstrip().startswith(":"):
            continue
        frame: dict[str, Any] = {"data": {}}
        for line in block.splitlines():
            if line.startswith("event: "):
                frame["event"] = line[7:]
            elif line.startswith("data: "):
                frame["data"] = json.loads(line[6:])
        frames.append(frame)
    return frames


def events_of(frames: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [f["data"] for f in frames if f.get("event") == name]


USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}]


async def test_end_to_end_tool_is_executed_and_fed_back(gateway):
    """模型要调工具 → 网关真的执行 → 结果回灌 → 模型接着说。"""
    http, _ = gateway
    tools = (await http.get("/api/v1/tools")).json()["items"]
    assert [t["name"] for t in tools] == ["echo", "now", "read_text_file", "ship"]

    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session["id"], "model": "tiny", "items": USER_ITEMS, "tools": tools},
    )
    frames = parse_sse(response.content)

    results = events_of(frames, "tool_result")
    assert len(results) == 1
    assert results[0]["status"] == "ok"
    assert "hi" in str(results[0]["output"])

    # 假上游收到两次请求：第二次带着工具结果
    assert len(SEEN) == 2
    second = SEEN[1]["messages"]
    assert any(m.get("role") == "tool" for m in second), second
    assert any(m.get("tool_calls") for m in second), second

    # 会话里成对落库
    messages = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
    types = [m["item_type"] for m in messages]
    assert types.count("function_call") == 1
    assert types.count("function_call_output") == 1


async def test_end_to_end_approval_round_trip(gateway, tmp_path):
    """需要确认的工具：挂起 → 界面批准 → 恢复请求接着跑完。"""
    http, harness = gateway
    NEXT_CALL.update({"name": "read_text_file", "arguments": {"path": "notes.md"}})
    workspace = Path(harness.kernel.config.base_dir) / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "notes.md").write_text("会议纪要", encoding="utf-8")

    tools = (await http.get("/api/v1/tools")).json()["items"]
    session = (await http.post("/api/v1/sessions", json={})).json()
    first = await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session["id"], "model": "tiny", "items": USER_ITEMS, "tools": tools},
    )
    frames = parse_sse(first.content)
    pending = events_of(frames, "tool.approval_required")
    assert len(pending) == 1
    assert not events_of(frames, "tool_result")
    # 挂起时只调了一次模型
    assert len(SEEN) == 1

    approvals = (
        await http.get(f"/api/v1/sessions/{session['id']}/tool-approvals?status=pending")
    ).json()["items"]
    assert [a["call_id"] for a in approvals] == ["call_e2e_1"]

    decided = await http.post(
        f"/api/v1/sessions/{session['id']}/tool-approvals/call_e2e_1",
        json={"decision": "approve"},
    )
    assert decided.json()["status"] == "approved"

    resumed = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "model": "tiny",
            "tools": tools,
            "tool_decisions": {"call_e2e_1": "approve"},
        },
    )
    resumed_frames = parse_sse(resumed.content)
    results = events_of(resumed_frames, "tool_result")
    assert len(results) == 1 and results[0]["status"] == "ok"
    assert "会议纪要" in str(results[0]["output"])

    # 恢复请求只调了一次模型（首轮被跳过），且这次带着工具结果
    assert len(SEEN) == 2
    assert any(m.get("role") == "tool" for m in SEEN[1]["messages"])


async def test_end_to_end_abandoned_approval_does_not_break_history(gateway):
    """用户没管审批就发新消息：悬空调用必须被收口，否则厂商直接 400。"""
    http, _ = gateway
    NEXT_CALL.update({"name": "read_text_file", "arguments": {"path": "notes.md"}})
    tools = (await http.get("/api/v1/tools")).json()["items"]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session["id"], "model": "tiny", "items": USER_ITEMS, "tools": tools},
    )
    assert len(SEEN) == 1

    # 不决定，直接发新消息；假上游这一轮不再要工具
    NEXT_CALL.update({"name": "", "arguments": {}})
    response = await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session["id"], "model": "tiny", "items": USER_ITEMS, "tools": tools},
    )
    assert response.status_code == 200
    assert len(SEEN) == 2
    last = SEEN[1]["messages"]
    calls = [c["id"] for m in last for c in (m.get("tool_calls") or [])]
    answered = [m.get("tool_call_id") for m in last if m.get("role") == "tool"]
    assert calls and set(calls) <= set(answered), last

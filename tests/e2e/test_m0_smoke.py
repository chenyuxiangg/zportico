"""M0 最小闭环的端到端验收。

不依赖厂商密钥：用 tests/fixtures/plugins/llm_fake 假适配器跑通
"内核 + 插件 + 客户端协议"的整条链路。

验收条目（设计文档 §13）：
1. 浏览器里能流式对话 → SSE 帧序列正确
2. 刷新后历史还在 → 会话与消息落库
3. 点"停止"能取消上游 → 真实端口上断开连接后上游生成器被关闭
4. 禁用 meter 插件后对话照常
"""
from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from portico.kernel.app import create_app
from portico.kernel.config import KernelConfig

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "fixtures" / "plugins"

MODELS = """
models:
  smart:
    - { provider: fake, model: fake-model, priority: 1 }
routing:
  default: smart
"""


def _config(tmp_path: Path, **overrides: Any) -> KernelConfig:
    models = tmp_path / "models.yaml"
    models.write_text(MODELS, encoding="utf-8")
    plugins = {"llm.litellm": {"enabled": False}}
    plugins.update(overrides.pop("plugins", {}))
    return KernelConfig(
        root=REPO,
        data_dir=tmp_path / "data",
        models_file=models,
        plugins_dirs=[FIXTURES],
        plugins=plugins,
        capabilities={"llm_provider": "llm.fake"},
        log_level="WARNING",
        **overrides,
    )


def _user_item(text: str) -> dict[str, Any]:
    return {"type": "message", "role": "user", "content": [{"type": "text", "text": text}]}


async def _collect_sse(client: httpx.AsyncClient, body: dict[str, Any]) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    async with client.stream("POST", "/api/v1/chat/stream", json=body) as resp:
        assert resp.status_code == 200, await resp.aread()
        frame: dict[str, Any] = {}
        async for line in resp.aiter_lines():
            if line.startswith(":"):
                continue
            if line.startswith("id: "):
                frame["id"] = int(line[4:])
            elif line.startswith("event: "):
                frame["event"] = line[7:]
            elif line.startswith("data: "):
                frame["data"] = json.loads(line[6:])
            elif line == "":
                if "event" in frame:
                    frames.append(frame)
                frame = {}
    return frames


async def test_m0_closed_loop(tmp_path: Path):
    app = create_app(_config(tmp_path))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/api/v1/health")).json()["status"] == "ok"
            assert "smart" in (await client.get("/api/v1/models")).json()["aliases"]

            session = (await client.post("/api/v1/sessions", json={"title": "验收"})).json()

            # 1. 流式对话
            frames = await _collect_sse(
                client, {"session_id": session["id"], "items": [_user_item("你好")]}
            )
            events = [f["event"] for f in frames]
            assert events[0] == "session.started"
            started = frames[0]["data"]
            assert started["generation_id"] == f"{session['id']}:{started['request_id']}"
            assert "text.delta" in events
            assert events[-1] == "done"
            assert [f["id"] for f in frames] == sorted(f["id"] for f in frames)
            text = "".join(f["data"]["text"] for f in frames if f["event"] == "text.delta")
            assert text == "echo: 你好"
            usage = next(f["data"] for f in frames if f["event"] == "usage")
            assert usage["output_tokens"] > 0

            # 2. 刷新后历史还在
            messages = (await client.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
            assert [m["role"] for m in messages] == ["user", "assistant"]
            assert messages[1]["content"][0]["text"] == "echo: 你好"
            assert messages[1]["usage"]["output_tokens"] > 0

            # 3. 用量落库
            usage_report = (await client.get("/api/v1/usage?group_by=model")).json()
            assert usage_report["items"]

            # 4. 禁用 meter 后对话照常
            disabled = await client.post("/api/v1/plugins/meter.sqlite/disable")
            assert disabled.json()["state"] == "disabled"
            frames = await _collect_sse(
                client, {"session_id": session["id"], "items": [_user_item("再来一句")]}
            )
            assert frames[-1]["event"] == "done"
            assert "".join(f["data"]["text"] for f in frames if f["event"] == "text.delta") == "echo: 再来一句"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_disconnect_cancels_upstream(tmp_path: Path):
    """真实端口上中途断开连接，网关必须取消上游请求（否则模型还在继续生成并计费）。"""
    app = create_app(_config(tmp_path, plugins={"llm.fake": {"config": {"delay": 0.05}}}))
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started, "网关没有在预期时间内启动"

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10.0) as client:
            async with client.stream(
                "POST", "/api/v1/chat/stream", json={"items": [_user_item("取消我")]}
            ) as resp:
                assert resp.status_code == 200
                async for line in resp.aiter_lines():
                    if line.startswith("event: text.delta"):
                        break  # 拿到第一个增量后立刻断开

        fake = app.state.kernel.capabilities.get("llm_provider")
        for _ in range(100):
            if fake.cancelled:
                break
            time.sleep(0.05)
        assert fake.cancelled >= 1, "客户端断开后上游没有被取消"
    finally:
        server.should_exit = True
        thread.join(timeout=10)

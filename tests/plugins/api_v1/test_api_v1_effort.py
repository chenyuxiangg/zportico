"""接口层的思考档位：进流之前就报错，别让用户等一个流内错误事件。

判据：
1. 型号不支持这个档位 → HTTP 400，正文说清是哪个型号、为什么；
2. 支持的档位 → 正常跑，并且原样传到模型适配器；
3. /api/v1/models 里能看到算好的能力（界面档位选择器的数据源）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"  # /chat/stream 需要 stream_encoder
sys.path.insert(0, str(PLUGIN_DIR))

USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}]

#: 能力表里有的两个型号：M4（强制思考、五档）与 M3（可关思考、没有档位）。
MODELS_YAML = """
models:
  m4:
    - { provider: minimax, model: MiniMax-M4, priority: 1 }
  m3:
    - { provider: minimax, model: MiniMax-M3, priority: 1 }
routing:
  default: m4
"""


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    models_path = tmp_path / "effort-models.yaml"
    models_path.write_text(MODELS_YAML, encoding="utf-8")
    harness.kernel.config.models_file = models_path
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787"
        ) as http:
            yield http, harness
    await harness.stop()


async def _session(http: httpx.AsyncClient) -> str:
    session = (await http.post("/api/v1/sessions", json={})).json()
    return str(session["id"])


async def test_unsupported_effort_is_rejected_before_streaming(client) -> None:
    """M4 强制思考：请求关思考要立刻 400，而不是先建流再报错。"""
    http, _ = client
    session_id = await _session(http)

    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "model": "m4",
            "items": USER_ITEMS,
            "params": {"reasoning_effort": "off"},
        },
    )

    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "invalid_request"
    assert "强制思考" in body["error"]["message"]
    assert "m4" in body["error"]["message"]


async def test_level_outside_the_model_range_is_rejected(client) -> None:
    """M3 没有档位（官方只支持开关思考）：要报错并说清可选值。"""
    http, _ = client
    session_id = await _session(http)

    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "model": "m3",
            "items": USER_ITEMS,
            "params": {"reasoning_effort": "high"},
        },
    )

    assert response.status_code == 400
    assert "不支持" in response.json()["error"]["message"]


async def test_supported_effort_reaches_the_provider(client) -> None:
    """支持的档位：正常跑，并原样传到模型适配器。"""
    http, harness = client
    session_id = await _session(http)

    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "model": "m4",
            "items": USER_ITEMS,
            "params": {"reasoning_effort": "high"},
        },
    )

    assert response.status_code == 200
    assert harness.fake_llm.requests
    assert harness.fake_llm.requests[0].params.reasoning_effort == "high"


async def test_models_endpoint_exposes_capabilities(client) -> None:
    """/api/v1/models 里能看到算好的能力。"""
    http, _ = client

    body = (await http.get("/api/v1/models")).json()

    caps = body["aliases"]["m4"][0]["caps"]
    assert caps["context_window"] == 1_000_000
    assert caps["reasoning_efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert caps["thinking"] == "always"

"""契约测试：api.v1 的请求级配置与凭证（`POST /chat/stream` 的 `overrides`）。

四条底线：

1. 凭证只接受 `${secret:NAME}` 引用，明文一律 400，且请求不发给上游；
2. 引用了没配的密钥、部署覆盖只给一半，都 400；
3. 解析出来的明文只到适配器，SSE 响应体与事件流里不能出现；
4. 带 overrides 的请求只接受本机界面（回环 Host + 同源 Origin）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

SECRET_NAME = "ZHIPUAI_API_KEY"
SECRET_VALUE = "sk-request-level-secret-value"
USER_ITEMS = [
    {"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}
]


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


@pytest.fixture
async def client(make_harness):
    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        # 带 overrides 的请求要求回环 Host，所以这里的 base_url 用 127.0.0.1
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787"
        ) as http:
            yield http, harness
    await harness.stop()


@pytest.fixture
async def remote_client(make_harness):
    """非回环 Host 的客户端：用来验证不带 overrides 的请求不受同源校验影响。"""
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


async def _chat(http: httpx.AsyncClient, **body: Any) -> httpx.Response:
    payload: dict[str, Any] = {"items": USER_ITEMS}
    payload.update(body)
    return await http.post("/api/v1/chat/stream", json=payload)


# ---------- 凭证只接受引用 ----------


async def test_plaintext_credential_is_rejected(client) -> None:
    http, harness = client
    response = await _chat(
        http, overrides={"credentials": {"zhipu": SECRET_VALUE}}
    )

    assert response.status_code == 400
    assert "明文" in response.json()["error"]["message"]
    assert harness.fake_llm.requests == []


async def test_unconfigured_secret_is_rejected(client) -> None:
    http, harness = client
    response = await _chat(
        http, overrides={"credentials": {"zhipu": f"${{secret:{SECRET_NAME}}}"}}
    )

    assert response.status_code == 400
    assert SECRET_NAME in response.json()["error"]["message"]
    assert harness.fake_llm.requests == []


async def test_half_deployment_override_is_rejected(client) -> None:
    http, _ = client
    response = await _chat(http, overrides={"provider": "zhipu"})

    assert response.status_code == 400
    assert "provider 与 model" in response.json()["error"]["message"]


async def test_unknown_override_field_is_rejected(client) -> None:
    """未知字段由请求校验层拦下（网关统一的 422），不会悄悄透传给管线。"""
    http, _ = client
    response = await _chat(http, overrides={"provider": "zhipu", "model": "glm-4.7", "timeout": 5})

    assert response.status_code == 422


# ---------- 引用被解析，且明文不外泄 ----------


async def test_referenced_secret_reaches_provider_only(client) -> None:
    http, harness = client
    harness.kernel.secrets.set(SECRET_NAME, SECRET_VALUE)

    response = await _chat(
        http,
        overrides={
            "provider": "zhipu",
            "model": "glm-4.7",
            "base_url": "https://open.bigmodel.cn/api/paas/v4",
            "credentials": {"zhipu": f"${{secret:{SECRET_NAME}}}"},
        },
    )

    assert response.status_code == 200
    bound = harness.fake_llm.requests[-1]
    assert bound.deployment is not None
    assert (bound.deployment.provider, bound.deployment.model) == ("zhipu", "glm-4.7")
    assert bound.credentials["zhipu"].get_secret_value() == SECRET_VALUE

    assert SECRET_VALUE not in response.text
    session_id = parse_sse(response.content)[0]["data"]["generation_id"].split(":")[0]
    events = (await http.get(f"/api/v1/sessions/{session_id}/events")).text
    assert SECRET_VALUE not in events
    assert "zhipu" in events  # 留痕记的是厂商名，不是值


async def test_override_does_not_change_session_model(client) -> None:
    """请求级配置只在这一轮有效：会话上记的别名不变。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={"model": "smart"})).json()

    await _chat(
        http,
        session_id=session["id"],
        items=USER_ITEMS,
        overrides={"provider": "zhipu", "model": "glm-4.7"},
    )

    assert harness.fake_llm.requests[-1].deployment.model == "glm-4.7"
    detail = (await http.get(f"/api/v1/sessions/{session['id']}")).json()
    assert detail["model"] == "smart"


# ---------- 同源校验 ----------


async def test_cross_site_origin_with_overrides_is_rejected(client) -> None:
    http, harness = client
    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "items": USER_ITEMS,
            "overrides": {"provider": "zhipu", "model": "glm-4.7"},
        },
        headers={"Origin": "http://evil.example"},
    )

    assert response.status_code == 403
    assert harness.fake_llm.requests == []


async def test_non_loopback_host_with_overrides_is_rejected(remote_client) -> None:
    http, harness = remote_client
    response = await _chat(http, overrides={"provider": "zhipu", "model": "glm-4.7"})

    assert response.status_code == 403
    assert harness.fake_llm.requests == []


async def test_same_origin_with_overrides_passes(client) -> None:
    http, harness = client
    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "items": USER_ITEMS,
            "overrides": {"provider": "zhipu", "model": "glm-4.7"},
        },
        headers={"Origin": "http://127.0.0.1:8787"},
    )

    assert response.status_code == 200
    assert harness.fake_llm.requests[-1].deployment.model == "glm-4.7"


async def test_plain_request_is_unaffected_by_origin_check(remote_client) -> None:
    """不带 overrides 的请求行为不变：非回环 Host 也能用（现有客户端不能被打断）。"""
    http, harness = remote_client
    response = await _chat(http)

    assert response.status_code == 200
    assert harness.fake_llm.requests[-1].deployment.model == "fake-model"


# ---------- 请求级超时与透传字段 ----------


async def test_request_timeout_and_vendor_reach_provider(client) -> None:
    http, harness = client
    response = await _chat(
        http,
        overrides={
            "provider": "zhipu",
            "model": "glm-4.7",
            "timeout_s": 5.0,
            "vendor": {"enable_thinking": True},
        },
    )

    assert response.status_code == 200
    bound = harness.fake_llm.requests[-1]
    assert bound.timeout_s == 5.0
    assert bound.request_vendor == {"enable_thinking": True}


async def test_timeout_out_of_range_is_rejected(client) -> None:
    http, harness = client
    for value in (0, -1, 4000):
        response = await _chat(http, overrides={"timeout_s": value})
        assert response.status_code == 400, value
    assert harness.fake_llm.requests == []


async def test_timeout_lands_in_the_event_trace(client) -> None:
    """留痕要能看出这一轮用了请求级超时。"""
    http, _ = client
    response = await _chat(http, overrides={"timeout_s": 12.0})
    session_id = parse_sse(response.content)[0]["data"]["generation_id"].split(":")[0]

    events = (await http.get(f"/api/v1/sessions/{session_id}/events")).json()
    rows = events["items"] if isinstance(events, dict) else events
    context = next(r for r in rows if r["type"] == "turn.context")
    assert context["payload"]["request"]["timeout_s"] == 12.0

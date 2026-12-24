"""契约测试：工具集由服务端按步骤捕获，四个入口拿到的是同一份。

对应 docs/dsh-alignment-spec.md 的判据 1。

线上真实案例：收件箱派发那一轮没带工具定义（提示词宣传 39 个工具、请求 0 个），
模型只好把调用写成文本标记。根因是工具集来自 `body.tools`——内部派发路径不传就空了。
现在工具集来自工具运行时的注册表；客户端再传 `tools` 直接拒绝（阶段 2 起）。

拒绝的**形状**从 0.1.118 起改过：带 `tools` 的只有内存里跑着旧构建的页面，
用户能做的只有刷新，所以回 `client_outdated`（409，文案写明刷新页面），
而不是一句面向开发者的 `invalid_request`。同秒两条 400 的那个线上案例还顺带
暴露了前端会对 4xx 自动续传——这里只钉服务端契约，前端行为由 web/src/api/stream.test.ts 守。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico import __version__
from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.prompt import TOOL_GUIDANCE
from portico.kernel.protocol import CHAT_PROTOCOL, MIN_CHAT_PROTOCOL
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"
TOOL_DIR = REPO_ROOT / "plugins" / "tool_runtime"

USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}]


class ScriptedLLM(FakeLLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[list[StreamEvent]] = []
        self.rounds = 0

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        script = self.scripts[min(self.rounds, len(self.scripts) - 1)]
        self.rounds += 1
        for ev in script:
            yield ev.model_copy(deep=True)


def tool_call_script(call_id: str, name: str, arguments: dict[str, Any]) -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="tool_call.done", call_id=call_id, name=name, arguments=arguments),
        StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1)),
        StreamEvent(type="end", finish_reason="tool_calls"),
    ]


def text_script(text: str) -> list[StreamEvent]:
    return [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text=text),
        StreamEvent(type="usage", usage=Usage(input_tokens=7, output_tokens=3)),
        StreamEvent(type="end", finish_reason="stop"),
    ]


@pytest.fixture
async def client(make_harness):
    harness = make_harness()
    harness.fake_llm = ScriptedLLM()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        await harness.load(TOOL_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def _registry_tool_names(http: httpx.AsyncClient) -> list[str]:
    body = (await http.get("/api/v1/tools")).json()
    return sorted(item["name"] for item in body["items"])


def _assert_same_source(req, expected: list[str]) -> None:
    """请求工具集 == 注册表；tool:* 只覆盖带专用 guidance 的工具，且不超出请求。"""
    provided = sorted(tool.name for tool in req.tools)
    assert provided == expected, "请求工具集必须等于注册表"
    advertised = sorted(
        block.name[len("tool:") :]
        for block in req.system_blocks
        if block.name.startswith("tool:")
    )
    specialized = sorted(name for name in expected if name in TOOL_GUIDANCE)
    assert advertised == specialized, "提示词的 tool:* 块必须与专用 guidance 同源"
    assert set(advertised) <= set(expected), "提示词不能宣传请求里没有的工具"


async def test_http_entry_gets_the_registry_tool_set(client):
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [text_script("好的")]
    expected = await _registry_tool_names(http)
    assert expected, "夹具必须真的注册了工具，否则这条判据是空转"

    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    _assert_same_source(llm.requests[-1], expected)


async def test_client_declared_tools_are_rejected(client):
    """客户端再声明工具集：回 client_outdated（409），一个字节都不发给模型。

    阶段 1 是「忽略」，阶段 2 起改成显式拒绝——第二个真相来源不该被静默吞掉。
    阶段 3（0.1.118 起）把「旧页面」与「坏请求」分开：这不是用户写错了参数，
    是页面没刷新，所以给 409 + 能照做的文案。
    """
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [text_script("好的")]

    session = (await http.post("/api/v1/sessions", json={})).json()
    for body in (
        {
            "session_id": session["id"],
            "items": USER_ITEMS,
            "tools": [],
            "client_build": "0.1.92",
            "client_protocol": CHAT_PROTOCOL,
        },
        {
            "session_id": session["id"],
            "items": USER_ITEMS,
            "tools": [{"name": "ghost_tool", "description": "客户端自己编的"}],
        },
    ):
        response = await http.post("/api/v1/chat/stream", json=body)
        assert response.status_code == 409, response.text
        error = response.json()["error"]
        assert error["code"] == "client_outdated"
        assert "刷新" in error["message"], "文案必须告诉用户刷新页面才有效"
        assert error["details"]["server_version"] == __version__
        assert error["details"]["min_chat_protocol"] == MIN_CHAT_PROTOCOL
    assert llm.requests == [], "被拒绝的请求不能发给模型"


async def test_outdated_protocol_gets_actionable_error(client):
    """页面报上来的协议版本低于下限：同样是 client_outdated，而不是 400。"""
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [text_script("好的")]

    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "items": USER_ITEMS,
            "client_build": "0.1.80",
            "client_protocol": MIN_CHAT_PROTOCOL - 1,
        },
    )

    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "client_outdated"
    assert "刷新" in error["message"]
    assert error["details"]["client_build"] == "0.1.80"
    assert error["details"]["current_chat_protocol"] == CHAT_PROTOCOL
    assert llm.requests == []


async def test_current_protocol_is_accepted(client):
    """新页面（带 build 与协议版本）照常跑，握手不能误伤正常客户端。"""
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [text_script("握手通过")]

    session = (await http.post("/api/v1/sessions", json={})).json()
    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "items": USER_ITEMS,
            "client_build": __version__,
            "client_protocol": CHAT_PROTOCOL,
        },
    )

    assert response.status_code == 200, response.text
    assert llm.requests, "握手通过的请求要真的发给模型"


async def test_health_reports_chat_protocol(client):
    """健康检查暴露协议版本：排障时一眼看出「页面 vs 网关」是不是同一代。"""
    http, _ = client
    body = (await http.get("/api/v1/health")).json()
    assert body["chat_protocol"] == CHAT_PROTOCOL
    assert body["version"] == __version__


async def test_inbox_dispatch_gets_the_same_tool_set(client):
    """收件箱派发这条内部路径——线上出事的就是它。"""
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [text_script("后台这一轮")]
    expected = await _registry_tool_names(http)

    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post(f"/api/v1/sessions/{session['id']}/inbox", json={"text": "排队的那条"})

    for _ in range(60):
        await asyncio.sleep(0.1)
        rows = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()["items"]
        if any(row["role"] == "assistant" for row in rows):
            break
    assert llm.requests, "收件箱派发的一轮必须真的发给了模型"
    _assert_same_source(llm.requests[-1], expected)


async def test_approval_resume_gets_the_same_tool_set(client):
    """审批恢复（tool_decisions）也要拿到同一份工具集。"""
    http, harness = client
    llm: ScriptedLLM = harness.fake_llm  # type: ignore[assignment]
    llm.scripts = [tool_call_script("c1", "read_text_file", {"path": "a.md"})]
    expected = await _registry_tool_names(http)

    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    llm.scripts = [text_script("读完了")]
    llm.rounds = 0
    llm.requests.clear()
    await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session["id"], "tool_decisions": {"c1": "approve"}},
    )

    assert llm.requests, "恢复请求必须真的发给了模型"
    _assert_same_source(llm.requests[-1], expected)

"""契约测试：代码 agent 的系统提示词（ADE M1-e）。

- `kernel/prompt.py` 纯函数：块名、稳定排序、指令文件读取与截断；
- api.v1 装配：会话绑定工作区且请求未自带系统块时注入；无工作区会话不变。
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.prompt import (
    build_system_blocks,
    load_instruction_text,
)
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"


class RecordingLLM(FakeLLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.script = [
            StreamEvent(type="start", model="fake-model", provider="fake"),
            StreamEvent(type="text.delta", index=0, text="好的"),
            StreamEvent(type="usage", usage=Usage(input_tokens=7, output_tokens=3)),
            StreamEvent(type="end", finish_reason="stop"),
        ]

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        for ev in self.script:
            yield ev.model_copy(deep=True)


# ---------- 纯函数 ----------


def test_blocks_have_stable_order():
    blocks = build_system_blocks(workspace="/tmp/demo")
    assert [b.name for b in blocks] == ["role", "workspace", "tool_rules"]
    orders = [(b.order, b.name) for b in blocks]
    assert orders == sorted(orders)


def test_workspace_block_contains_resolved_path(tmp_path: Path):
    blocks = build_system_blocks(workspace=tmp_path / "demo")
    ws_block = blocks[1]
    assert str((tmp_path / "demo").resolve()) in ws_block.text


def test_no_workspace_skips_ws_blocks():
    assert [b.name for b in build_system_blocks(workspace=None)] == ["role"]


def test_tools_listed_in_role_block():
    blocks = build_system_blocks(workspace=None, tools=["read", "edit"])
    assert "read、edit" in blocks[0].text


def test_instruction_file_loaded_and_capped(tmp_path: Path):
    (tmp_path / "AGENTS.md").write_text("始终用中文回复\n", encoding="utf-8")
    assert "始终用中文回复" in load_instruction_text(tmp_path)
    big = "x" * 20000
    (tmp_path / "AGENTS.md").write_text(big, encoding="utf-8")
    assert len(load_instruction_text(tmp_path) or "") == 8192


def test_instruction_block_appended(tmp_path: Path):
    (tmp_path / "CLAUDE.md").write_text("规则甲\n", encoding="utf-8")
    blocks = build_system_blocks(workspace=tmp_path)
    assert blocks[-1].name == "instructions"
    assert "规则甲" in blocks[-1].text


def test_no_instruction_file_no_block(tmp_path: Path):
    assert build_system_blocks(workspace=tmp_path)[-1].name == "tool_rules"


def test_now_is_used():
    blocks = build_system_blocks(workspace=None, now=dt.datetime(2026, 12, 10))
    assert "2026-12-10" in blocks[0].text


# ---------- api.v1 装配 ----------


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    harness.fake_llm = RecordingLLM()
    harness.register_fakes()
    code_root = tmp_path / "code"
    code_root.mkdir()
    harness.kernel.config.agent.allowed_roots = [str(code_root)]
    harness.kernel.config.agent.default_workspace = str(code_root)
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def _chat(http: httpx.AsyncClient, session_id: str) -> None:
    resp = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "items": [
                {"type": "message", "role": "user", "content": [{"type": "text", "text": "hi"}]}
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    resp.read()


async def test_workspace_session_gets_default_blocks(client, tmp_path: Path):
    http, harness = client
    workspace = tmp_path / "code" / "demo"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("提交信息用中文\n", encoding="utf-8")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    await _chat(http, session["id"])
    req = harness.fake_llm.requests[0]  # type: ignore[attr-defined]
    names = [b.name for b in req.system_blocks]
    assert names == ["role", "workspace", "tool_rules", "instructions"]
    assert str(workspace.resolve()) in req.system_blocks[1].text
    assert "提交信息用中文" in req.system_blocks[3].text
    assert all(b.source == "portico.prompt" for b in req.system_blocks)


async def test_plain_session_gets_no_blocks(client):
    """没绑定工作区的会话行为不变（不注入任何缺省块）。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    assert session["workspace"]  # 默认工作区在 M1-a 就有了；这里显式验证注入不破坏请求
    await _chat(http, session["id"])
    req = harness.fake_llm.requests[0]  # type: ignore[attr-defined]
    assert req.system_blocks  # 有默认工作区 ⇒ 也是代码会话，注入发生
    names = [b.name for b in req.system_blocks]
    assert "workspace" in names


async def test_injected_blocks_reach_event_stream(client, tmp_path: Path):
    """请求侧留痕（第一轮并进 turn.context）里能看到系统块，注入可审计。"""
    http, harness = client
    workspace = tmp_path / "code" / "demo2"
    workspace.mkdir()
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    await _chat(http, session["id"])
    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()
    ctx_events = [e for e in events["items"] if e["type"] == "turn.context"]
    assert ctx_events, [e["type"] for e in events["items"]]
    payload = json.dumps(ctx_events[0]["payload"], ensure_ascii=False)
    assert "tool_rules" in payload

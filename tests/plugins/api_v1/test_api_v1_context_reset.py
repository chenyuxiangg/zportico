"""契约测试：重置会话上下文（POST /context/reset）。

线上背景：`sess_af504f650fd04a21` 的长会话被反复压缩与退化污染到无法恢复，过去
只能新建会话，但新建会话会开一个新 worktree，正在改的文件就丢了。这个端点只推
`compacted_through_seq`：模型从零开始，工作区与 worktree 一个字节不动。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

USER_ITEMS = [
    {"type": "message", "role": "user", "content": [{"type": "text", "text": "hi"}]}
]


class EchoLLM(FakeLLMProvider):
    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        yield StreamEvent(type="text.delta", index=0, text="好的")
        yield StreamEvent(type="usage", usage=Usage(input_tokens=7, output_tokens=3))
        yield StreamEvent(type="end", finish_reason="stop")


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    harness.fake_llm = EchoLLM()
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
            yield http, harness, tmp_path
    await harness.stop()


async def _chat(http: httpx.AsyncClient, session_id: str, text: str = "hi") -> None:
    items = [{"type": "message", "role": "user", "content": [{"type": "text", "text": text}]}]
    resp = await http.post("/api/v1/chat/stream", json={"session_id": session_id, "items": items})
    assert resp.status_code == 200, resp.text
    await resp.aread()


async def test_reset_drops_history_for_the_model_but_keeps_the_workspace(client):
    http, harness, tmp_path = client
    workspace = tmp_path / "code" / "reset"
    workspace.mkdir(parents=True)
    (workspace / "keep.txt").write_text("还在改的文件\n", encoding="utf-8")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()

    for _ in range(3):
        await _chat(http, session["id"])
    resp = await http.post(f"/api/v1/sessions/{session['id']}/context/reset")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reset"] is True
    assert body["dropped_items"] >= 3
    assert body["through_seq"] > 0

    await _chat(http, session["id"], text="重置后接着做")
    request = harness.fake_llm.requests[-1]
    texts = [item.text() for item in request.items]
    # 只剩一句极短的 checkpoint + 重置后的新消息，旧对话不再出现
    assert any("上下文已由用户重置" in text for text in texts)
    assert any(text == "重置后接着做" for text in texts)
    assert not any(text == "hi" for text in texts)
    # 工作区文件一个字节没动
    assert (workspace / "keep.txt").read_text(encoding="utf-8") == "还在改的文件\n"


async def test_reset_is_audited_and_idempotent(client):
    http, harness, tmp_path = client
    workspace = tmp_path / "code" / "reset2"
    workspace.mkdir(parents=True)
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    await _chat(http, session["id"])

    first = (await http.post(f"/api/v1/sessions/{session['id']}/context/reset")).json()
    second = (await http.post(f"/api/v1/sessions/{session['id']}/context/reset")).json()
    # 没有新消息时再重置一次是幂等的：cutoff 不动
    assert first["through_seq"] == second["through_seq"]

    # 审计事件落在 session_events（type=context.reset），带 cutoff 与条数
    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    resets = [event for event in events if event.get("type") == "context.reset"]
    assert len(resets) >= 2
    payload = resets[-1]["payload"]
    assert payload["through_seq"] == first["through_seq"]
    assert payload["dropped_items"] >= 1


async def test_reset_requires_messages(client):
    http, _harness, tmp_path = client
    workspace = tmp_path / "code" / "empty"
    workspace.mkdir(parents=True)
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    resp = await http.post(f"/api/v1/sessions/{session['id']}/context/reset")
    assert resp.status_code == 400
    assert "没有任何消息" in resp.text

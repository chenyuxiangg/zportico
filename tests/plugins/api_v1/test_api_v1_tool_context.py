"""契约测试：工具执行的会话上下文与展示元数据（ADE M1-b）。

- 管线把会话工作区放进工具执行上下文（api.v1 服务端注入，客户端传的不算数）；
- 提供者返回 `ToolResult` 时，meta 只给界面（事件流 + 条目 vendor + SSE 帧），
  不回灌给模型的正文。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from helpers import write_plugin

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"
TOOL_DIR = REPO_ROOT / "plugins" / "tool_runtime"

CAPTURE_PLUGIN_CODE = '''
"""测试用工具提供者：捕获执行上下文，返回带 meta 的结果。"""
from portico.kernel.tooling import TOOL_PROVIDER_CAPABILITY, ToolResult, ToolSpec
from portico.sdk import PluginBase

CAPTURED: dict = {}


class CaptureProvider:
    plugin_id = "test.capture"

    def tools(self):
        return [
            ToolSpec(
                name="where_am_i",
                description="报告这次执行的上下文",
                parameters={"type": "object", "properties": {}},
                requires_approval=False,
                timeout_s=5,
                provider=self.plugin_id,
            )
        ]

    async def execute(self, name, arguments, *, context=None):
        CAPTURED.update(context or {})
        return ToolResult(
            value={"context": context or {}},
            meta={"path": "src/calc.py", "exit_code": 0},
        )


class Plugin(PluginBase):
    async def setup(self, ctx):
        ctx.capabilities.provide(TOOL_PROVIDER_CAPABILITY, CaptureProvider(), priority=20)
'''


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


def parse_sse(raw: bytes) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw.decode("utf-8").split("\n\n"):
        if not block.strip() or block.lstrip().startswith(":"):
            continue
        frame: dict[str, Any] = {"data": {}}
        for line in block.splitlines():
            if line.startswith("id: "):
                frame["id"] = int(line[4:])
            elif line.startswith("event: "):
                frame["event"] = line[7:]
            elif line.startswith("data: "):
                frame["data"] = json.loads(line[6:])
        frames.append(frame)
    return frames


@pytest.fixture
def capture_plugin_dir(tmp_path: Path) -> Path:
    # 注意：内核启动时会自动发现 <root>/plugins 下的插件，这里放在它外面，
    # 由 harness.load 在启动后显式装载，避免「插件 id 重复」。
    return write_plugin(tmp_path / "extra_plugins", "test.capture", code=CAPTURE_PLUGIN_CODE)


@pytest.fixture
async def client(make_harness, capture_plugin_dir: Path, tmp_path: Path):
    harness = make_harness()
    harness.fake_llm = ScriptedLLM()
    harness.register_fakes()
    code_root = tmp_path / "code"
    code_root.mkdir()
    harness.kernel.config.agent.allowed_roots = [str(code_root)]
    harness.kernel.config.agent.default_workspace = str(code_root)
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        await harness.load(TOOL_DIR)
        await harness.load(capture_plugin_dir)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def _chat(
    http: httpx.AsyncClient, harness, *, session_id: str | None = None, metadata: dict | None = None
) -> bytes:
    harness.fake_llm.scripts = [  # type: ignore[attr-defined]
        tool_call_script("call_1", "where_am_i", {}),
        text_script("完成"),
    ]
    harness.fake_llm.rounds = 0  # type: ignore[attr-defined]
    # 工具集由服务端按步骤捕获：请求体不再带 tools（传了会 400）。
    body: dict[str, Any] = {}
    if session_id:
        body["session_id"] = session_id
    if metadata:
        body["metadata"] = metadata
    resp = await http.post("/api/v1/chat/stream", json=body)
    assert resp.status_code == 200, resp.text
    return resp.content


async def test_provider_receives_session_workspace(client, tmp_path: Path):
    """会话绑定了工作区时，工具执行的 context 里带 workspace。"""
    http, harness = client
    code_root = tmp_path / "code"
    workspace = code_root / "demo"
    workspace.mkdir()
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    raw = await _chat(http, harness, session_id=session["id"])
    frames = parse_sse(raw)
    tool_results = [f["data"] for f in frames if f["event"] == "tool_result"]
    assert tool_results, frames
    captured_ws = tool_results[0]["output"]  # 输出是 JSON 文本
    assert json.loads(captured_ws)["context"]["workspace"] == str(workspace)


async def test_client_metadata_workspace_is_ignored(client, tmp_path: Path):
    """客户端在 metadata 里伪造的 workspace 不生效。"""
    http, harness = client
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    session = (await http.post("/api/v1/sessions", json={})).json()
    raw = await _chat(http, harness, session_id=session["id"], metadata={"workspace": str(outside)})
    frames = parse_sse(raw)
    tool_results = [f["data"] for f in frames if f["event"] == "tool_result"]
    assert json.loads(tool_results[0]["output"])["context"]["workspace"] != str(outside)


async def test_tool_result_sse_frame_carries_meta(client):
    """SSE 的 tool_result 帧带 meta，正文不带 meta。"""
    http, harness = client
    raw = await _chat(http, harness)
    frames = parse_sse(raw)
    tool_results = [f["data"] for f in frames if f["event"] == "tool_result"]
    assert tool_results[0]["meta"] == {"path": "src/calc.py", "exit_code": 0}
    # meta 只给界面：回灌给模型的正文里没有它
    assert "meta" not in json.loads(tool_results[0]["output"])


async def test_tool_meta_persisted_in_message_meta(client):
    """meta 落进 messages.meta_json（经条目 vendor），刷新后工具卡还能拿到。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    await _chat(http, harness, session_id=session["id"])
    messages = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()
    tool_items = [m for m in messages["items"] if m["item_type"] == "function_call_output"]
    assert tool_items, messages
    meta = tool_items[0]["meta"]
    assert meta["vendor"]["meta"] == {"path": "src/calc.py", "exit_code": 0}
    assert meta["vendor"]["status"] == "ok"

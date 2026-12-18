"""阶段 4 遗留项：`model/selection` 投影（规格 §2.3）。

要守的三条：

1. **不进模型历史**——它描述路由，不是模型看到的内容；混进去模型会以为自己
   说过这些话。
2. **完整选择**——请求头的别名（alias）、路由结果（provider/model/deployment）
   都留着，否则排查「这轮为什么换了模型」时缺一半。
3. **pending / lastUsed 切换**——请求头里有、还没落定的选择记 `pending`；同一
   alias 落定后清掉，最近一次选择留 `lastUsed`。

纪律：红了只能放宽预算、延长等待或修判据，不许改被测对象。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_log import derive_messages, project_model_selection  # noqa: E402

USER_ITEMS = [
    {"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}
]


def _selection(
    alias: str | None = "fast",
    *,
    status: str = "pending",
    model: str = "deepseek-v4-flash",
    provider: str = "ark",
    turn_id: str = "t1",
    log_seq: int = 1,
) -> dict[str, Any]:
    return {
        "type": "model/selection",
        "turn_id": turn_id,
        "log_seq": log_seq,
        "payload": {
            "alias": alias,
            "provider": provider,
            "model": model,
            "deployment": None,
            "status": status,
        },
    }


# ---------- 纯函数：投影 ----------


def test_projection_is_empty_without_events():
    assert project_model_selection([]) == {"lastUsed": None, "pending": None}


def test_projection_keeps_full_selection():
    """完整选择：alias、provider、model、deployment、轮次与序号都留着。"""
    out = project_model_selection([_selection("fast")])
    assert out["lastUsed"]["alias"] == "fast"
    assert out["lastUsed"]["provider"] == "ark"
    assert out["lastUsed"]["model"] == "deepseek-v4-flash"
    assert out["lastUsed"]["turn_id"] == "t1"
    assert out["lastUsed"]["log_seq"] == 1
    assert "deployment" in out["lastUsed"]


def test_settle_clears_pending():
    """同一个 alias 落定后 pending 清掉，lastUsed 指向最新一次。"""
    out = project_model_selection(
        [_selection("fast", log_seq=1), _selection("fast", status="settled", log_seq=2)]
    )
    assert out["pending"] is None
    assert out["lastUsed"]["log_seq"] == 2


def test_pending_survives_when_not_settled():
    out = project_model_selection([_selection("fast")])
    assert out["pending"] is not None
    assert out["pending"]["alias"] == "fast"


def test_settle_for_other_alias_does_not_clear_pending():
    """落定的是另一个 alias 时，pending 不能被顺手清掉。"""
    out = project_model_selection(
        [
            _selection("fast", log_seq=1),
            _selection("deep", status="settled", log_seq=2),
        ]
    )
    assert out["pending"] is not None
    assert out["pending"]["alias"] == "fast"
    assert out["lastUsed"]["alias"] == "deep"


def test_only_selection_events_are_considered():
    """别的类型的事件混进来不影响投影。"""
    out = project_model_selection(
        [
            {"type": "user/message", "log_seq": 1, "payload": {"text": "hi"}},
            _selection("fast", log_seq=2),
            {"type": "assistant/message", "log_seq": 3, "payload": {"text": "yo"}},
        ]
    )
    assert out["lastUsed"]["log_seq"] == 2


def test_selection_stays_out_of_model_history():
    """判据核心：`model/selection` 不进派生历史。"""
    events = [
        {
            "type": "user/message",
            "log_seq": 1,
            "turn_id": "t1",
            "payload": {"session_id": "s1", "item": USER_ITEMS[0], "seq": 1},
        },
        _selection("fast", log_seq=2),
        {
            "type": "assistant/message",
            "log_seq": 3,
            "turn_id": "t1",
            "payload": {"session_id": "s1", "item": USER_ITEMS[0], "seq": 2},
        },
    ]
    derived = derive_messages(events)
    assert [row["role"] for row in derived] == ["user", "assistant"]


# ---------- 端到端：真的跑一轮 ----------


class TextLLM(FakeLLMProvider):
    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        for ev in [
            StreamEvent(type="start", model="fake-model", provider="fake"),
            StreamEvent(type="text.delta", index=0, text="好"),
            StreamEvent(type="usage", usage=Usage(input_tokens=3, output_tokens=1)),
            StreamEvent(type="end", finish_reason="stop"),
        ]:
            yield ev.model_copy(deep=True)


def parse_sse(raw: bytes) -> list[dict]:
    frames = []
    for block in raw.decode("utf-8").split("\n\n"):
        data_line = next((ln for ln in block.splitlines() if ln.startswith("data: ")), None)
        if data_line is None:
            continue
        frames.append({"data": json.loads(data_line[len("data: ") :])})
    return frames


@pytest.fixture
async def client(make_harness):
    harness = make_harness()
    harness.fake_llm = TextLLM()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def test_turn_records_selection_in_log(client):
    """跑一轮之后日志里有 model/selection，且已经落定（pending 被清）。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    plugin = harness.kernel.plugins.get("api.v1").instance
    events = plugin.store.log.events(session["id"])
    selections = [e for e in events if e["type"] == "model/selection"]
    assert selections, "这一轮必须留下模型选择记录"
    assert any(e["payload"].get("status") == "pending" for e in selections)

    projection = plugin.model_selection(session["id"])
    assert projection["lastUsed"] is not None
    assert projection["pending"] is None


async def test_selection_does_not_show_up_as_message(client):
    """投影不进历史：会话消息里只有 user 与 assistant 两条。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    messages = (await http.get(f"/api/v1/sessions/{session['id']}/messages")).json()
    rows = messages.get("items") if isinstance(messages, dict) else messages
    assert [row["role"] for row in rows] == ["user", "assistant"]

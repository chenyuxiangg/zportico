"""契约测试：压缩句柄的还原入口（session_history 能力 + recall 工具）。

压缩把冷素材的正文换成句柄，句柄里带 `call_id`；正文一直在 `messages` 里。
这条链路由两半组成：api_v1 暴露只读的 `session_history`，tools.recall 把它
映射成一个 `recall` 工具。这里分别测两半，以及它们接起来的样子。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
API_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"
RECALL_DIR = REPO_ROOT / "plugins" / "tools_recall"
TOOL_RUNTIME_DIR = REPO_ROOT / "plugins" / "tool_runtime"


@pytest.fixture
async def client(make_harness):
    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(API_DIR)
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(RECALL_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def _seed_output(http, harness, *, call_id: str, text: str) -> str:
    session = (await http.post("/api/v1/sessions", json={})).json()
    plugin = harness.kernel.plugins.get("api.v1").instance
    plugin.store.add_item(
        session_id=session["id"],
        item_type="function_call_output",
        role="tool",
        content=[{"type": "text", "text": text}],
        meta={"call_id": call_id},
        turn_id="sess:req_seed",
    )
    return session["id"]


async def test_session_history_returns_original_output(client):
    """能力按 call_id 取回原文；不存在的 id 返回 None（不抛错）。"""
    http, harness = client
    session_id = await _seed_output(
        http, harness, call_id="call_abc", text="第一行\n第二行"
    )

    history = harness.kernel.capabilities.get("session_history")
    assert history is not None
    found = history.tool_output(session_id, "call_abc")
    assert found is not None
    assert found["text"] == "第一行\n第二行"
    assert found["seq"] > 0
    assert history.tool_output(session_id, "call_missing") is None
    # 会话不存在 / 参数为空都只返回 None，不炸调用方
    assert history.tool_output("", "call_abc") is None
    assert history.tool_output(session_id, "") is None


async def test_recall_tool_is_registered(client):
    """tools.recall 把 provider 挂到工具能力上，工具名是 recall。"""
    _http, harness = client
    providers = [
        binding.impl for binding in harness.kernel.capabilities.providers("tool_provider")
    ]
    names = {spec.name for provider in providers for spec in provider.tools()}
    assert "recall" in names
    recall = next(
        spec
        for provider in providers
        for spec in provider.tools()
        if spec.name == "recall"
    )
    assert recall.requires_approval is False
    assert "call_id" in recall.parameters["properties"]


async def test_recall_returns_original_text(client):
    """端到端：写入一条原始结果 → 通过 recall 工具取回。"""
    http, harness = client
    session_id = await _seed_output(
        http, harness, call_id="call_xyz", text="被压缩淘汰的原文" * 30
    )
    provider = _recall_provider(harness)
    result = await provider.execute(
        "recall", {"call_id": "call_xyz"}, context={"session_id": session_id}
    )
    assert "被压缩淘汰的原文" in result.value
    assert result.meta["recall"]["call_id"] == "call_xyz"
    assert result.meta["recall"]["truncated"] is False


async def test_recall_truncates_and_reports(client):
    http, harness = client
    session_id = await _seed_output(http, harness, call_id="call_big", text="x" * 5000)
    provider = _recall_provider(harness)
    result = await provider.execute(
        "recall",
        {"call_id": "call_big", "max_chars": 400},
        context={"session_id": session_id},
    )
    assert result.meta["recall"]["truncated"] is True
    assert "已截断" in result.value
    assert len(result.value) < 1000


async def test_recall_rejects_missing_call_id_and_unknown_id(client):
    http, harness = client
    session_id = await _seed_output(http, harness, call_id="call_ok", text="原文")
    provider = _recall_provider(harness)
    with pytest.raises(ValueError, match="invalid_arguments"):
        await provider.execute("recall", {}, context={"session_id": session_id})
    with pytest.raises(ValueError, match="not_found"):
        await provider.execute(
            "recall", {"call_id": "call_nope"}, context={"session_id": session_id}
        )
    with pytest.raises(ValueError, match="no_session"):
        await provider.execute("recall", {"call_id": "call_ok"}, context={})


def _recall_provider(harness):
    providers = [
        binding.impl for binding in harness.kernel.capabilities.providers("tool_provider")
    ]
    return next(provider for provider in providers if hasattr(provider, "_service"))


async def test_recall_by_seq_range_reads_original_history(client):
    """facts 索引只剩 seq 时，recall(seq_range) 能按序号取回原文。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    plugin_ = harness.kernel.plugins.get("api.v1").instance
    for text in ("第一条原文", "第二条原文", "第三条原文"):
        plugin_.store.add_message(
            session_id=session["id"],
            role="user",
            content=[{"type": "text", "text": text}],
        )
    provider = _recall_provider(harness)
    result = await provider.execute(
        "recall",
        {"seq_range": "1-2", "max_chars": 4000},
        context={"session_id": session["id"]},
    )
    assert "第一条原文" in result.value and "第二条原文" in result.value
    assert "[seq 1" in result.value and "[seq 2" in result.value
    assert "第三条原文" not in result.value
    assert result.meta["recall"]["seq_range"] == "1-2"


async def test_recall_rejects_ambiguous_arguments(client):
    http, harness = client
    session_id = await _seed_output(http, harness, call_id="call_x", text="原文")
    provider = _recall_provider(harness)
    with pytest.raises(ValueError, match="恰好传一个"):
        await provider.execute(
            "recall",
            {"call_id": "call_x", "seq_range": "1-2"},
            context={"session_id": session_id},
        )
    with pytest.raises(ValueError, match="恰好传一个"):
        await provider.execute("recall", {}, context={"session_id": session_id})
    with pytest.raises(ValueError, match="格式"):
        await provider.execute(
            "recall",
            {"seq_range": "bad"},
            context={"session_id": session_id},
        )

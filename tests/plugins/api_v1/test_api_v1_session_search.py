"""会话搜索：`GET /sessions?q=` 命中标题或任意消息正文。

搜索框里的 `%` / `_` 是普通字符（SQL LIKE 已转义），且必须与
`updated_at`（最后对话时间）游标分页兼容。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"


@pytest.fixture
async def client(make_harness):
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


async def _create(http: httpx.AsyncClient, title: str) -> dict:
    response = await http.post("/api/v1/sessions", json={"title": title})
    assert response.status_code == 201, response.text
    return response.json()


async def _search(http: httpx.AsyncClient, q: str, **params) -> list[str]:
    response = await http.get("/api/v1/sessions", params={"q": q, **params})
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


def _store(harness):
    return harness.kernel.plugins.get("api.v1").instance.store


async def test_search_matches_session_title(client):
    http, _ = client
    hit = await _create(http, "修复登录问题")
    miss = await _create(http, "无关会话")

    assert await _search(http, "登录") == [hit["id"]]
    # 首尾空白不算查询：等价于不传，返回全部
    assert set(await _search(http, "  ")) == {hit["id"], miss["id"]}


async def test_search_matches_message_content(client):
    http, harness = client
    hit = await _create(http, "第一条")
    miss = await _create(http, "第二条")
    _store(harness).add_message(
        session_id=hit["id"],
        role="user",
        content=[{"type": "text", "text": "数据库迁移失败，请帮忙看看"}],
        turn_id="t1",
    )
    _store(harness).add_message(
        session_id=miss["id"],
        role="user",
        content=[{"type": "text", "text": "完全无关的内容"}],
        turn_id="t1",
    )

    assert await _search(http, "迁移") == [hit["id"]]
    assert await _search(http, "不存在") == []


async def test_search_escapes_like_wildcards(client):
    http, _ = client
    percent = await _create(http, "进度 100% 完成")
    plain = await _create(http, "进度 1000 完成")

    # 未转义时 `%` 是通配符，会同时命中两条。
    assert await _search(http, "100%") == [percent["id"]]
    assert plain["id"] not in await _search(http, "100%")
    assert await _search(http, "100_") == []


async def test_search_keeps_updated_at_cursor_pagination(client):
    http, _ = client
    created = [await _create(http, f"共同关键词 {index}") for index in range(3)]
    await _create(http, "干扰会话")

    first = (
        await http.get("/api/v1/sessions", params={"q": "共同关键词", "limit": 1})
    ).json()
    assert len(first["items"]) == 1
    assert first["next_cursor"]

    second = (
        await http.get(
            "/api/v1/sessions",
            params={"q": "共同关键词", "limit": 1, "cursor": first["next_cursor"]},
        )
    ).json()
    assert len(second["items"]) == 1
    assert second["next_cursor"]
    ids = {first["items"][0]["id"], second["items"][0]["id"]}
    assert ids <= {item["id"] for item in created}

    third = (
        await http.get(
            "/api/v1/sessions",
            params={"q": "共同关键词", "limit": 1, "cursor": second["next_cursor"]},
        )
    ).json()
    assert len(third["items"]) == 1
    assert third["items"][0]["id"] not in ids
    assert third["next_cursor"] is None

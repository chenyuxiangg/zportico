"""契约测试：附件（对齐 DSH 的 attachment）。

覆盖三件事：

1. 上传面：流式落盘、大小上限、会话隔离、本机来源限制、删除；
2. 请求面：消息里只带 `vendor.attachment_id`，真正发给模型前才展开成
   图片 data URL / 内联文本 / `file` 分段；
3. 排队面：会话正忙时入队的带附件消息不能只剩下正文。
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.types import ContentPart, Item

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"  # /chat/stream 需要 stream_encoder
sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_attachments import (  # noqa: E402
    AttachmentStore,
    Limits,
    classify,
    expand_items,
    safe_filename,
)
from portico_api_v1_store import utcnow_iso  # noqa: E402

#: 1x1 的 PNG（够用来验 MIME 与 data URL 展开）。
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AAAwAB/AH3"
    "w1nJAAAAAElFTkSuQmCC"
)
PNG_B64 = base64.b64encode(PNG_BYTES).decode()


def _api_v1(harness) -> object:
    return harness.kernel.plugins.get("api.v1").instance


@pytest.fixture
async def client(make_harness):
    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        # 上传要求回环 Host（会落盘，和写设置同类）。
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787"
        ) as http:
            yield http, harness
    await harness.stop()


async def _new_session(http: httpx.AsyncClient) -> str:
    session = (await http.post("/api/v1/sessions", json={})).json()
    return str(session["id"])


async def _upload(
    http: httpx.AsyncClient,
    session_id: str,
    *,
    name: str,
    data: bytes = b"hello",
    mime: str = "text/plain",
) -> httpx.Response:
    return await http.post(
        f"/api/v1/sessions/{session_id}/attachments",
        params={"filename": name},
        content=data,
        headers={"content-type": mime},
    )


def _user_item(parts: list[dict]) -> dict:
    return {"type": "message", "role": "user", "content": parts}


def _ref(attachment: dict) -> dict:
    """客户端会发的引用分段：只带 id 与文件名，不带字节。"""
    return {
        "type": "file",
        "vendor": {
            "attachment_id": attachment["id"],
            "filename": attachment["filename"],
        },
    }


# ---------- 上传面 ----------


async def test_upload_png_lands_on_disk_with_metadata(client):
    http, _ = client
    session_id = await _new_session(http)
    response = await _upload(http, session_id, name="shot.png", data=PNG_BYTES, mime="image/png")
    assert response.status_code == 201
    body = response.json()
    assert body["kind"] == "image"
    assert body["mime_type"] == "image/png"
    assert body["size"] == len(PNG_BYTES)
    assert len(body["sha256"]) == 64
    assert body["url"] == f"/api/v1/sessions/{session_id}/attachments/{body['id']}"

    listing = (await http.get(f"/api/v1/sessions/{session_id}/attachments")).json()
    assert [item["id"] for item in listing["items"]] == [body["id"]]
    assert listing["max_bytes"] > 0
    assert listing["max_inline_image_bytes"] > 0


async def test_download_inlines_only_whitelisted_images(client):
    http, _ = client
    session_id = await _new_session(http)
    image = (
        await _upload(http, session_id, name="a.png", data=PNG_BYTES, mime="image/png")
    ).json()
    got = await http.get(f"/api/v1/sessions/{session_id}/attachments/{image['id']}")
    assert got.status_code == 200
    assert got.content == PNG_BYTES
    assert got.headers["content-type"] == "image/png"
    assert got.headers["content-disposition"].startswith("inline")
    assert got.headers["x-content-type-options"] == "nosniff"

    # 上传的 HTML 不能内联渲染（同源下等于允许跑脚本），一律按下载。
    page = (
        await _upload(
            http, session_id, name="x.html", data=b"<script>alert(1)</script>", mime="text/html"
        )
    ).json()
    assert (
        await http.get(f"/api/v1/sessions/{session_id}/attachments/{page['id']}")
    ).headers["content-disposition"].startswith("attachment")
    forced = await http.get(
        f"/api/v1/sessions/{session_id}/attachments/{image['id']}?download=true"
    )
    assert forced.headers["content-disposition"].startswith("attachment")


async def test_upload_rejects_empty_and_oversized(make_harness):
    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        _api_v1(harness)._ctx.config.attachment_max_mb = 1  # 1 MiB 上限，省得传 32 MiB
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787"
        ) as http:
            session_id = await _new_session(http)
            empty = await _upload(http, session_id, name="e.txt", data=b"")
            assert empty.status_code == 400
            assert empty.json()["error"]["code"] == "invalid_request"

            big = await _upload(http, session_id, name="big.bin", data=b"x" * (2 * 1024 * 1024))
            assert big.status_code == 413
            assert big.json()["error"]["code"] == "attachment_too_large"
            # 失败的上传不能留下半条记录（也不能留半个文件）
            listing = (await http.get(f"/api/v1/sessions/{session_id}/attachments")).json()
            assert listing["items"] == []
    await harness.stop()


async def test_upload_requires_loopback_origin(client):
    http, harness = client
    session_id = await _new_session(http)
    transport = httpx.ASGITransport(app=harness.kernel.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://example.com") as remote:
        response = await remote.post(
            f"/api/v1/sessions/{session_id}/attachments",
            params={"filename": "a.txt"},
            content=b"hi",
            headers={"content-type": "text/plain"},
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "permission_denied"


async def test_attachment_is_session_scoped(client):
    http, _ = client
    first = await _new_session(http)
    second = await _new_session(http)
    attachment = (await _upload(http, first, name="a.txt")).json()
    assert (
        await http.get(f"/api/v1/sessions/{second}/attachments/{attachment['id']}")
    ).status_code == 404
    assert (await http.get(f"/api/v1/sessions/{second}/attachments")).json()["items"] == []


async def test_delete_attachment_removes_row_and_file(client):
    http, _ = client
    session_id = await _new_session(http)
    attachment = (await _upload(http, session_id, name="a.txt")).json()
    assert (
        await http.delete(f"/api/v1/sessions/{session_id}/attachments/{attachment['id']}")
    ).status_code == 204
    assert (
        await http.get(f"/api/v1/sessions/{session_id}/attachments/{attachment['id']}")
    ).status_code == 404
    again = await http.delete(f"/api/v1/sessions/{session_id}/attachments/{attachment['id']}")
    assert again.status_code == 404


async def test_unknown_session_upload_is_404(client):
    http, _ = client
    assert (await _upload(http, "sess_missing", name="a.txt")).status_code == 404


async def test_missing_filename_is_rejected(client):
    http, _ = client
    session_id = await _new_session(http)
    response = await http.post(
        f"/api/v1/sessions/{session_id}/attachments",
        content=b"hi",
        headers={"content-type": "text/plain"},
    )
    assert response.status_code == 400
    assert "文件名" in response.json()["error"]["message"]


async def test_filename_can_come_from_header(client):
    http, _ = client
    session_id = await _new_session(http)
    response = await http.post(
        f"/api/v1/sessions/{session_id}/attachments",
        content=b"hi",
        headers={
            "content-type": "text/plain",
            "x-portico-filename": "notes/readme.txt",
        },
    )
    assert response.status_code == 201
    # 路径段被剥掉，只剩文件名
    assert response.json()["filename"] == "readme.txt"


# ---------- 请求面 ----------


async def test_image_reference_becomes_data_url_for_model(client):
    http, harness = client
    session_id = await _new_session(http)
    attachment = (
        await _upload(http, session_id, name="shot.png", data=PNG_BYTES, mime="image/png")
    ).json()
    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "items": [_user_item([{"type": "text", "text": "看看这个"}, _ref(attachment)])],
        },
    )
    assert response.status_code == 200
    sent = harness.fake_llm.requests[-1]
    images = [part for item in sent.items for part in item.content if part.type == "image"]
    assert len(images) == 1
    assert images[0].mime_type == "image/png"
    assert images[0].data == PNG_B64
    # 有图就必须路由到声明了 vision 的部署
    assert "vision" in sent.required_caps

    # 落库的是引用而不是字节：历史里不能出现 base64。
    history = (await http.get(f"/api/v1/sessions/{session_id}/messages")).json()
    raw = json.dumps(history, ensure_ascii=False)
    assert attachment["id"] in raw
    assert PNG_B64 not in raw


async def test_text_attachment_is_inlined_and_pdf_stays_file(client):
    http, harness = client
    session_id = await _new_session(http)
    note = (
        await _upload(
            http, session_id, name="note.md", data=b"# title\nbody", mime="text/markdown"
        )
    ).json()
    blob = (
        await _upload(http, session_id, name="doc.pdf", data=b"%PDF-1.4 fake", mime="application/pdf")
    ).json()
    await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "items": [_user_item([{"type": "text", "text": "两个附件"}, _ref(note), _ref(blob)])],
        },
    )
    sent = harness.fake_llm.requests[-1]
    parts = [part for item in sent.items for part in item.content]
    texts = "".join(part.text or "" for part in parts if part.type == "text")
    assert '<attachment name="note.md">' in texts
    assert "# title" in texts
    files = [part for part in parts if part.type == "file"]
    assert len(files) == 1
    assert files[0].vendor["filename"] == "doc.pdf"
    assert files[0].data == base64.b64encode(b"%PDF-1.4 fake").decode()


async def test_attachment_only_message_sets_title_from_filename(client):
    http, _ = client
    session_id = await _new_session(http)
    attachment = (
        await _upload(http, session_id, name="设计稿.png", data=PNG_BYTES, mime="image/png")
    ).json()
    await http.post(
        "/api/v1/chat/stream",
        json={"session_id": session_id, "items": [_user_item([_ref(attachment)])]},
    )
    session = (await http.get(f"/api/v1/sessions/{session_id}")).json()
    assert session["title"] == "设计稿.png"


async def test_foreign_attachment_reference_is_rejected(client):
    http, harness = client
    first = await _new_session(http)
    second = await _new_session(http)
    attachment = (await _upload(http, first, name="secret.txt")).json()
    before = len(harness.fake_llm.requests)
    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": second,
            "items": [_user_item([{"type": "text", "text": "偷看"}, _ref(attachment)])],
        },
    )
    assert response.status_code == 400
    assert attachment["id"] in response.json()["error"]["message"]
    assert len(harness.fake_llm.requests) == before


async def test_unknown_attachment_reference_is_rejected(client):
    http, harness = client
    session_id = await _new_session(http)
    before = len(harness.fake_llm.requests)
    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "items": [
                _user_item(
                    [{"type": "text", "text": "?"}, _ref({"id": "att_nope", "filename": "x"})]
                )
            ],
        },
    )
    assert response.status_code == 400
    assert len(harness.fake_llm.requests) == before


async def test_history_attachment_survives_replay(client):
    """第二轮要看得到第一轮的图：历史里的引用同样会被展开。"""
    http, harness = client
    session_id = await _new_session(http)
    attachment = (
        await _upload(http, session_id, name="first.png", data=PNG_BYTES, mime="image/png")
    ).json()
    await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "items": [_user_item([{"type": "text", "text": "第一轮"}, _ref(attachment)])],
        },
    )
    await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "items": [_user_item([{"type": "text", "text": "第二轮"}])],
        },
    )
    sent = harness.fake_llm.requests[-1]
    images = [part for item in sent.items for part in item.content if part.type == "image"]
    assert len(images) == 1
    assert images[0].data == PNG_B64


async def test_history_attachment_deleted_becomes_placeholder(client):
    """附件在历史里被删掉后：老引用退化成一行说明，这一轮照常跑。"""
    http, harness = client
    session_id = await _new_session(http)
    attachment = (
        await _upload(http, session_id, name="gone.png", data=PNG_BYTES, mime="image/png")
    ).json()
    await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "items": [_user_item([{"type": "text", "text": "第一轮"}, _ref(attachment)])],
        },
    )
    assert (
        await http.delete(f"/api/v1/sessions/{session_id}/attachments/{attachment['id']}")
    ).status_code == 204
    response = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "items": [_user_item([{"type": "text", "text": "还在吗"}])],
        },
    )
    assert response.status_code == 200
    sent = harness.fake_llm.requests[-1]
    texts = "".join(
        part.text or "" for item in sent.items for part in item.content if part.type == "text"
    )
    assert "已删除" in texts
    assert not [part for item in sent.items for part in item.content if part.type == "image"]


# ---------- 排队面 ----------


async def test_queued_message_keeps_attachments(client):
    """会话正忙时排队的消息要把 items 整条留下（只存正文会丢图）。"""
    http, harness = client
    session_id = await _new_session(http)
    attachment = (
        await _upload(http, session_id, name="q.png", data=PNG_BYTES, mime="image/png")
    ).json()
    harness.fake_llm.delay = 0.3
    try:
        first = asyncio.create_task(
            http.post(
                "/api/v1/chat/stream",
                json={
                    "session_id": session_id,
                    "items": [_user_item([{"type": "text", "text": "跑久一点"}])],
                },
            )
        )
        # 等这一轮真的跑起来（_running 有了任务）
        for _ in range(200):
            if _api_v1(harness)._session_busy(session_id):
                break
            await asyncio.sleep(0.02)
        assert _api_v1(harness)._session_busy(session_id)

        queued = await http.post(
            "/api/v1/chat/stream",
            json={
                "session_id": session_id,
                "items": [_user_item([{"type": "text", "text": "排队的图"}, _ref(attachment)])],
            },
        )
        assert queued.status_code == 200
        assert b"queued" in queued.content

        body = (await http.get(f"/api/v1/sessions/{session_id}/inbox")).json()
        assert len(body["items"]) == 1
        entry = body["items"][0]
        assert entry["items"], "排队的消息必须保留 items"
        assert entry["items"][0]["content"][-1]["vendor"]["attachment_id"] == attachment["id"]
        await first
    finally:
        harness.fake_llm.delay = 0


# ---------- 纯函数 ----------


def test_safe_filename_and_classify():
    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename("a\x00b.txt") == "ab.txt"
    assert safe_filename("") == "attachment"
    assert len(safe_filename("x" * 500)) == 200
    assert classify("a.png", "image/png") == "image"
    assert classify("a.py", "application/octet-stream") == "text"
    assert classify("a.bin", "application/octet-stream") == "file"


def _memory_store(tmp_path: Path) -> AttachmentStore:
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE attachments (id TEXT PRIMARY KEY, session_id TEXT, filename TEXT,"
        " mime_type TEXT, kind TEXT, size INTEGER, sha256 TEXT, path TEXT, created_at TEXT);"
    )
    return AttachmentStore(conn, tmp_path)


def _add_image(store: AttachmentStore, tmp_path: Path, ident: str, size: int) -> None:
    target = tmp_path / f"{ident}.png"
    target.write_bytes(b"x" * size)
    store._conn.execute(
        "INSERT INTO attachments VALUES (?,?,?,?,?,?,?,?,?)",
        (ident, "s1", f"{ident}.png", "image/png", "image", size, "", str(target), utcnow_iso()),
    )
    store._conn.commit()


def _add_text(store: AttachmentStore, tmp_path: Path, ident: str, filename: str, size: int) -> None:
    """登记一个文本附件（内容就是 size 个字节的假文）。"""
    target = tmp_path / filename
    target.write_bytes(b"x" * size)
    store._conn.execute(
        "INSERT INTO attachments VALUES (?,?,?,?,?,?,?,?,?)",
        (ident, "s1", filename, "text/plain", "text", size, "", str(target), utcnow_iso()),
    )
    store._conn.commit()


def test_expand_items_respects_total_text_budget(tmp_path: Path):
    """文本附件的总量预算用完后，旧附件只留名字，内容不进上下文。

    单文件上限管不住总量：20 份 60KB 的文档合起来就是 1.2MB，一次就把
    上下文撑爆——线上那次的指令被砍到只剩 3 个字就是这么来的。
    """
    store = _memory_store(tmp_path)
    _add_text(store, tmp_path, "att_old", "old.md", 40)
    _add_text(store, tmp_path, "att_new", "new.md", 40)
    items = [
        Item(
            type="message",
            role="user",
            content=[ContentPart(type="file", vendor={"attachment_id": "att_old"})],
        ),
        Item(
            type="message",
            role="user",
            content=[ContentPart(type="file", vendor={"attachment_id": "att_new"})],
        ),
    ]
    out = expand_items(
        items,
        store=store,
        session_id="s1",
        limits=Limits(max_inline_text_bytes_total=50),
    )
    # 最近优先：最后一份留下，前面那份退化成带文件名的占位
    assert out[0].content[0].type == "text"
    assert "old.md" in (out[0].content[0].text or "")
    assert "未随请求上传" in (out[0].content[0].text or "")
    assert out[1].content[0].type == "text"
    assert (out[1].content[0].text or "").startswith('<attachment name="new.md">')


def test_text_attachment_within_total_budget_is_inlined(tmp_path: Path):
    """总量预算够时，文本附件照常内联（别把正常用法一起砍掉）。"""
    store = _memory_store(tmp_path)
    _add_text(store, tmp_path, "att_txt", "doc.md", 40)
    out = expand_items(
        [
            Item(
                type="message",
                role="user",
                content=[ContentPart(type="file", vendor={"attachment_id": "att_txt"})],
            )
        ],
        store=store,
        session_id="s1",
        limits=Limits(max_inline_text_bytes_total=512),
    )
    assert (out[0].content[0].text or "").startswith('<attachment name="doc.md">')


def test_text_attachments_keep_total_budget_under_limit(tmp_path: Path):
    """多份文本附件内联起来的总量不能超过预算（预算是一个总量，不是每份一份）。"""
    store = _memory_store(tmp_path)
    for index in range(5):
        _add_text(store, tmp_path, f"att_{index}", f"doc{index}.md", 30)
    items = [
        Item(
            type="message",
            role="user",
            content=[ContentPart(type="file", vendor={"attachment_id": f"att_{index}"})],
        )
        for index in range(5)
    ]
    out = expand_items(
        items, store=store, session_id="s1", limits=Limits(max_inline_text_bytes_total=70)
    )
    inlined = [
        part
        for item in out
        for part in item.content
        if (part.text or "").startswith("<attachment")
    ]
    placeholders = [
        part
        for item in out
        for part in item.content
        if "未随请求上传" in (part.text or "")
    ]
    # 总量 70 字节：最近优先只够内联两份（30+30），其余三份退化成占位
    assert len(inlined) == 2
    assert len(placeholders) == 3


def test_expand_items_respects_image_budget(tmp_path: Path):
    """超预算的旧图退化成占位文字（对齐 DSH 的 image-offload）。"""
    store = _memory_store(tmp_path)
    _add_image(store, tmp_path, "att_old", 8)
    _add_image(store, tmp_path, "att_new", 8)
    items = [
        Item(
            type="message",
            role="user",
            content=[ContentPart(type="image", vendor={"attachment_id": "att_old"})],
        ),
        Item(
            type="message",
            role="user",
            content=[ContentPart(type="image", vendor={"attachment_id": "att_new"})],
        ),
    ]
    out = expand_items(
        items, store=store, session_id="s1", limits=Limits(max_inline_image_bytes=8)
    )
    # 最近优先：最后一张留下，前面那张退化成文字
    assert out[0].content[0].type == "text"
    assert "省略" in (out[0].content[0].text or "")
    assert out[1].content[0].type == "image"


def test_text_attachment_is_truncated(tmp_path: Path):
    store = _memory_store(tmp_path)
    target = tmp_path / "long.txt"
    target.write_bytes("行\n".encode() * 100)
    store._conn.execute(
        "INSERT INTO attachments VALUES (?,?,?,?,?,?,?,?,?)",
        ("att_txt", "s1", "long.txt", "text/plain", "text", 200, "", str(target), utcnow_iso()),
    )
    store._conn.commit()
    out = expand_items(
        [Item(type="message", role="user", content=[ContentPart(type="file", vendor={"attachment_id": "att_txt"})])],
        store=store,
        session_id="s1",
        limits=Limits(inline_text_bytes=8),
    )
    text = out[0].content[0].text or ""
    assert text.startswith('<attachment name="long.txt">')
    assert "只内联了前" in text

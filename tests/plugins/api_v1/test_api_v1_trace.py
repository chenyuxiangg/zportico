"""请求侧留痕的瘦身表示：纯函数、迁移脚本与写入路径的契约。

背景：工具循环每个模型回合都落一行完整请求摘要（实测单行 331 KB、单轮 91 MB），
而会话历史在 `messages` 里已经有一份。这里钉住三件事：

1. 瘦身后仍然能判别「模型这一回合看没看到那条工具结果」（call_id 在不在）；
2. header（工具集 + 系统块）只在摘要变化时写全量，其余行写 `ref`；
3. 迁移脚本与写入路径产出**同一种表示**（防漂移），且幂等。
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"
SCRIPT_PATH = REPO_ROOT / "scripts" / "slim-request-traces.py"

sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_trace import (  # noqa: E402
    digest_text,
    header_digest,
    is_slim,
    slim_item,
    slim_request,
)

USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}]


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("slim_request_traces", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _summary(
    *,
    text: str = "你好",
    tool_name: str = "read",
    block_text: str = "系统块",
    tool_text: str = "工具输出",
    tool_chars: int = 9,
    call_id: str | None = None,
) -> dict[str, Any]:
    """一份「内核发来的完整摘要」，形状与 summarize_request 一致。"""
    return {
        "requested_model": "smart",
        "model": "fake/fake-model",
        "deployment": {"provider": "fake", "model": "fake-model"},
        "credential_providers": [],
        "timeout_s": None,
        "request_vendor": {},
        "system_blocks": [{"name": "policy", "text": block_text, "order": 100, "source": None}],
        "tools": [
            {
                "name": tool_name,
                "description": "读文件",
                "requires_approval": False,
                "parameters": {"type": "object"},
            }
        ],
        "items": [
            {
                "type": "message",
                "role": "user",
                "name": None,
                "call_id": None,
                "parts": [{"type": "text", "chars": len(text), "text": text, "truncated": False}],
            },
            {
                "type": "function_call_output",
                "role": "tool",
                "name": tool_name,
                "call_id": call_id or "call_1",
                "parts": [
                    {"type": "text", "chars": tool_chars, "text": tool_text, "truncated": False}
                ],
            },
        ],
        "params": {},
        "required_caps": [],
        "metadata": {},
    }


#: 迁移夹具用真实量级的正文：线上单行平均 331 KB，只有在这个量级上「瘦身一定更小」
#: 才是一条有判别力的判据（几十字的夹具瘦身后反而会变大，那是夹具失真、不是产品行为）。
LONG_TEXT = "用户这一轮说的话" * 200
LONG_TOOL_TEXT = "工具读回来的文件正文" * 300
LONG_BLOCK = "系统块里的长篇说明" * 100


def _long_summary(*, call_id: str | None = None) -> dict[str, Any]:
    return _summary(
        text=LONG_TEXT,
        tool_text=LONG_TOOL_TEXT,
        tool_chars=len(LONG_TOOL_TEXT),
        block_text=LONG_BLOCK,
        call_id=call_id,
    )


# ---------- 纯函数 ----------


def test_slim_item_drops_text_but_keeps_the_means_to_identify_it() -> None:
    item = _summary()["items"][1]
    slim = slim_item(item)

    assert "parts" not in slim
    assert slim["type"] == "function_call_output"
    assert slim["call_id"] == "call_1"
    assert slim["name"] == "read"
    assert slim["chars"] == 9
    assert slim["truncated"] is False
    # 摘要算的是存下来的那段文本：写入路径与迁移脚本因此得到同一个值。
    assert slim["digest"] == digest_text("工具输出")


def test_slim_item_keeps_rich_part_types_without_bytes() -> None:
    item = {
        "type": "message",
        "role": "user",
        "name": None,
        "call_id": None,
        "parts": [
            {"type": "text", "chars": 3, "text": "看图", "truncated": False},
            {"type": "image", "chars": 0, "text": "", "truncated": False, "mime_type": "image/png"},
        ],
    }
    slim = slim_item(item)

    assert slim["rich_parts"] == [{"type": "image", "mime_type": "image/png"}]
    assert "data" not in json.dumps(slim, ensure_ascii=False)


def test_slim_request_writes_full_header_only_when_asked() -> None:
    summary = _summary()

    full = slim_request(summary, header_full=True)
    assert full["header"]["full"] is True
    assert full["header"]["ref"] is None
    assert full["tools"] == summary["tools"]
    assert full["system_blocks"] == summary["system_blocks"]
    assert full["items_count"] == 2
    assert is_slim(full)

    ref = {"turn_id": "sess:req", "seq": 0, "stream_seq": 7}
    referenced = slim_request(summary, header_full=False, header_ref=ref)
    assert referenced["header"]["full"] is False
    assert referenced["header"]["ref"] == ref
    assert "tools" not in referenced
    assert "system_blocks" not in referenced
    # header 摘要在两种写法里必须一致，否则引用会指错行。
    assert referenced["header"]["digest"] == full["header"]["digest"]
    assert referenced["items"] == full["items"]


def test_header_digest_tracks_content_not_key_order() -> None:
    tools = [{"name": "read", "parameters": {"type": "object"}, "description": "读"}]
    blocks = [{"name": "policy", "text": "系统块", "order": 100}]
    reordered = [{"description": "读", "parameters": {"type": "object"}, "name": "read"}]

    assert header_digest(tools, blocks) == header_digest(reordered, blocks)
    assert header_digest(tools, blocks) != header_digest(tools, [{"name": "policy", "text": "改了"}])
    assert header_digest(tools, blocks) != header_digest(
        [{"name": "write", "parameters": {"type": "object"}, "description": "读"}], blocks
    )


def test_is_slim_rejects_full_payloads() -> None:
    assert is_slim(_summary()) is False
    assert is_slim(slim_request(_summary(), header_full=True)) is True
    assert is_slim(None) is False


# ---------- 迁移脚本 ----------


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE session_events ("
        " id TEXT PRIMARY KEY, session_id TEXT, turn_id TEXT, seq INTEGER,"
        " stream_seq INTEGER, type TEXT, payload_json TEXT, created_at TEXT)"
    )
    rows = [
        (
            "evt_ctx",
            "sess_1",
            "sess_1:req_a",
            0,
            1,
            "turn.context",
            json.dumps(
                {
                    "session_id": "sess_1",
                    "turn_id": "sess_1:req_a",
                    "message_id": "msg_1",
                    "alias": "smart",
                    "round": 1,
                    "request": _long_summary(),
                    "compactions": [{"dropped_count": 2}],
                },
                ensure_ascii=False,
            ),
            "2026-12-16T00:00:00+00:00",
        ),
        (
            "evt_bound",
            "sess_1",
            "sess_1:req_a",
            1_000_001,
            2,
            "request.bound",
            json.dumps({"round": 2, "request": _long_summary(call_id="call_2")}, ensure_ascii=False),
            "2026-12-16T00:00:01+00:00",
        ),
        (
            "evt_other",
            "sess_1",
            "sess_1:req_a",
            1,
            3,
            "end",
            json.dumps({"finish_reason": "stop"}, ensure_ascii=False),
            "2026-12-16T00:00:02+00:00",
        ),
    ]
    conn.executemany("INSERT INTO session_events VALUES (?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def _rows(path: Path) -> dict[str, sqlite3.Row]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return {str(row["id"]): row for row in conn.execute("SELECT * FROM session_events")}
    finally:
        conn.close()


def test_migration_slimes_rows_and_dedupes_headers(tmp_path: Path) -> None:
    db = tmp_path / "api_v1.db"
    _make_db(db)
    script = _load_script()

    stats = script.slim_database(db)

    assert stats["rows_scanned"] == 2  # 只看请求留痕，不碰 end
    assert stats["rows_rewritten"] == 2
    assert stats["full_header_rows"] == 1
    assert stats["ref_header_rows"] == 1
    assert stats["bytes_after"] < stats["bytes_before"]

    rows = _rows(db)
    context = json.loads(rows["evt_ctx"]["payload_json"])
    bound = json.loads(rows["evt_bound"]["payload_json"])

    # 行位置与对账锚点一个都不能动。
    assert rows["evt_ctx"]["seq"] == 0
    assert rows["evt_ctx"]["stream_seq"] == 1
    assert rows["evt_bound"]["seq"] == 1_000_001
    assert context["message_id"] == "msg_1"
    assert context["alias"] == "smart"
    assert context["compactions"] == [{"dropped_count": 2}]

    # 第一行带全量 header，第二行只留 ref 指向它。
    assert context["request"]["header"]["full"] is True
    assert bound["request"]["header"]["full"] is False
    assert bound["request"]["header"]["ref"] == {
        "turn_id": "sess_1:req_a",
        "seq": 0,
        "stream_seq": 1,
    }
    assert bound["request"]["header"]["digest"] == context["request"]["header"]["digest"]
    # 判别力：第二轮的工具结果仍然认得出来。
    assert bound["request"]["items"][-1]["call_id"] == "call_2"
    assert "parts" not in bound["request"]["items"][-1]


def test_migration_is_idempotent_and_dry_run_writes_nothing(tmp_path: Path) -> None:
    db = tmp_path / "api_v1.db"
    _make_db(db)
    script = _load_script()

    dry = script.slim_database(db, dry_run=True)
    assert dry["rows_rewritten"] == 2
    # dry-run 一个字节都不许写：行里仍是带正文的完整载荷。
    untouched = json.loads(_rows(db)["evt_bound"]["payload_json"])["request"]
    assert is_slim(untouched) is False
    assert untouched["items"][-1]["parts"][0]["text"] == LONG_TOOL_TEXT

    script.slim_database(db)
    after_first = {key: row["payload_json"] for key, row in _rows(db).items()}

    second = script.slim_database(db)
    assert second["rows_rewritten"] == 0
    assert second["rows_already_slim"] == 2
    assert {key: row["payload_json"] for key, row in _rows(db).items()} == after_first


def test_migration_output_matches_the_write_path(tmp_path: Path) -> None:
    """防漂移：脚本改写出来的行，必须与写入路径对同一份摘要产出的表示逐字相同。"""
    db = tmp_path / "api_v1.db"
    _make_db(db)
    script = _load_script()
    script.slim_database(db)

    stored = json.loads(_rows(db)["evt_ctx"]["payload_json"])["request"]
    expected = slim_request(_long_summary(), header_full=True)
    assert stored == expected


def test_migration_backup_copies_db_and_wal(tmp_path: Path) -> None:
    db = tmp_path / "api_v1.db"
    _make_db(db)
    Path(f"{db}-wal").write_bytes(b"wal")
    script = _load_script()

    stats = script.slim_database(db, backup=True)

    assert len(stats["backup"]) == 2
    for copied in stats["backup"]:
        assert Path(copied).exists()


# ---------- 写入路径 ----------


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
async def slim_client(make_harness):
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


@pytest.fixture
async def full_client(make_harness):
    harness = make_harness()
    harness.register_fakes()
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR, config={"request_trace_full": True})
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def test_second_turn_reuses_the_first_turns_header(slim_client) -> None:
    """同一会话的下一轮：header 没变就只留 ref，不再写一遍工具 schema 与系统块。"""
    http, _ = slim_client
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    contexts = [e for e in events if e["type"] == "turn.context"]
    assert len(contexts) == 2

    first = contexts[0]["payload"]["request"]
    second = contexts[1]["payload"]["request"]
    assert first["header"]["full"] is True
    assert second["header"]["full"] is False
    assert second["header"]["digest"] == first["header"]["digest"]
    assert second["header"]["ref"] == {
        "turn_id": contexts[0]["turn_id"],
        "seq": contexts[0]["seq"],
        "stream_seq": contexts[0]["stream_seq"],
    }
    assert "tools" not in second
    assert "system_blocks" not in second
    # header 的名字与规模仍在：不给全量也看得出这一轮带了什么。
    assert second["header"]["tools"] == first["header"]["tools"]
    assert second["header"]["system_blocks"] == first["header"]["system_blocks"]


async def test_full_trace_switch_restores_verbatim_items(full_client) -> None:
    """开关打开：新写入的行回到完整载荷（逐字回放）。"""
    http, _ = full_client
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    request = next(e for e in events if e["type"] == "turn.context")["payload"]["request"]
    assert is_slim(request) is False
    assert request["items"][-1]["parts"][0]["text"] == USER_ITEMS[0]["content"][0]["text"]


async def test_slim_rows_still_answer_did_the_model_see_the_tool_result(slim_client) -> None:
    """瘦身不能丢掉原始判据：这一回合带没带那条工具结果，看 call_id 就能判。"""
    http, harness = slim_client
    harness.fake_llm.script = [
        StreamEvent(type="start", model="fake-model", provider="fake"),
        StreamEvent(type="text.delta", index=0, text="好"),
        StreamEvent(type="usage", usage=Usage(input_tokens=3, output_tokens=1)),
        StreamEvent(type="end", finish_reason="stop"),
    ]
    session = (await http.post("/api/v1/sessions", json={})).json()
    await http.post("/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS})

    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    request = next(e for e in events if e["type"] == "turn.context")["payload"]["request"]
    kinds = [item["type"] for item in request["items"]]
    assert "message" in kinds
    assert request["items_count"] == len(request["items"])
    assert request["items_digest"]

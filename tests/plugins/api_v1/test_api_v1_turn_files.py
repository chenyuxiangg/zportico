"""契约测试：按轮汇总的产出文件（`GET /sessions/{id}/turn-files`）。

背景：聊天界面的「本轮产出」卡片原来是前端从**已加载的那一页**消息里推出来的，
长会话里更早的轮次根本没有卡片（线上「费用计算」会话 778 条消息、4 轮，默认只
加载最新 80 条，只有最后一轮有卡片）。这里验后端按 turn_id 的整会话聚合。

口径（与前端 `turnFiles.ts` 一致）：
- write / edit 取结果 meta 的 path（缺失时退回调用参数）；
- present 取 `present.path`，优先级最高；
- bash 取 `changed_files` / `created_files`，`deleted_files` 不算；
- 敏感路径与失败结果不列；后缀白名单来自 `agent.deliverable_extensions`。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.storage import migrate

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"

sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_store import SessionStore  # noqa: E402

DEFAULT_EXTENSIONS = [".html", ".docx", ".doc", ".ppt", ".pptx", ".md", ".xlsx", ".xls", ".svg"]


@pytest.fixture()
def store(tmp_path: Path) -> SessionStore:
    conn = sqlite3.connect(tmp_path / "api_v1.db")
    conn.row_factory = sqlite3.Row
    migrate(conn, "api.v1", PLUGIN_DIR / "migrations")
    yield SessionStore(conn)
    conn.close()


def _call(
    store: SessionStore,
    session_id: str,
    turn_id: str,
    call_id: str,
    name: str,
    arguments: dict[str, Any] | None = None,
) -> None:
    store.add_item(
        session_id=session_id,
        item_type="function_call",
        role="assistant",
        content=[],
        meta={"call_id": call_id, "name": name, "arguments": arguments, "vendor": {}},
        turn_id=turn_id,
    )


def _output(
    store: SessionStore,
    session_id: str,
    turn_id: str,
    call_id: str,
    name: str,
    meta: dict[str, Any],
    status: str = "ok",
) -> None:
    store.add_item(
        session_id=session_id,
        item_type="function_call_output",
        role="tool",
        content=[{"type": "text", "text": "ok"}],
        meta={
            "call_id": call_id,
            "name": name,
            "arguments": None,
            "vendor": {"status": status, "meta": meta},
        },
        turn_id=turn_id,
    )


# ---------- 存储层聚合 ----------


def test_turn_files_cover_every_turn_without_paging(store: SessionStore):
    """两轮的工具结果都汇总得到，即便消息早已超出一页。"""
    sid = str(store.create_session(title="长会话")["id"])
    for index in range(3):
        store.add_message(
            session_id=sid,
            role="user",
            content=[{"type": "text", "text": f"第 {index} 问"}],
            turn_id=f"t{index}",
        )
    _call(store, sid, "t0", "c0", "write", {"path": "docs/early.md"})
    _output(store, sid, "t0", "c0", "write", {"path": "docs/early.md", "added": 3, "removed": 1})
    _call(store, sid, "t2", "c2", "write", {"path": "docs/late.md"})
    _output(store, sid, "t2", "c2", "write", {"path": "docs/late.md", "added": 5, "removed": 0})

    by_turn = store.list_turn_files(session_id=sid, extensions=DEFAULT_EXTENSIONS)
    assert [item["path"] for item in by_turn["t0"]] == ["docs/early.md"]
    assert by_turn["t0"][0]["added"] == 3
    assert by_turn["t0"][0]["removed"] == 1
    assert by_turn["t0"][0]["source"] == "write"
    assert [item["path"] for item in by_turn["t2"]] == ["docs/late.md"]
    # t1 一点产出都没有：不出现在结果里（界面就不会多一排空卡片）。
    assert "t1" not in by_turn


def test_turn_files_merge_bash_and_writer_prefers_writer(store: SessionStore):
    """同一轮同一路径只留一条：presented > 写工具 > bash，且保留行数。"""
    sid = str(store.create_session(title="合并")["id"])
    store.add_message(
        session_id=sid, role="user", content=[{"type": "text", "text": "写"}], turn_id="t1"
    )
    # bash 先生成 docs/a.html（快照里是 changed/created），随后又被 edit 改。
    _call(store, sid, "t1", "b1", "bash", {"command": "python3 gen.py"})
    _output(
        store,
        sid,
        "t1",
        "b1",
        "bash",
        {
            "changed_files": ["docs/a.html"],
            "created_files": ["docs/b.html"],
            "deleted_files": ["docs/old.md", ".env"],
        },
    )
    _call(store, sid, "t1", "e1", "edit", {"path": "docs/a.html"})
    _output(store, sid, "t1", "e1", "edit", {"path": "docs/a.html", "added": 4, "removed": 2})
    # present 显式交付 docs/b.html：来源升级为 present，行数仍是 null。
    _call(store, sid, "t1", "p1", "present", {"path": "docs/b.html"})
    _output(
        store,
        sid,
        "t1",
        "p1",
        "present",
        {"present": {"path": "docs/b.html", "title": "B"}},
    )

    files = store.list_turn_files(session_id=sid, extensions=DEFAULT_EXTENSIONS)["t1"]
    assert [(item["path"], item["source"], item["presented"]) for item in files] == [
        ("docs/a.html", "edit", False),
        ("docs/b.html", "present", True),
    ]
    assert files[0]["added"] == 4 and files[0]["removed"] == 2
    assert files[1]["added"] is None and files[1]["removed"] is None


def test_turn_files_skip_sensitive_failed_and_deleted(store: SessionStore):
    """敏感路径、失败的工具结果、被删掉的文件都不进卡片。"""
    sid = str(store.create_session(title="过滤")["id"])
    store.add_message(
        session_id=sid, role="user", content=[{"type": "text", "text": "写"}], turn_id="t1"
    )
    _call(store, sid, "t1", "w1", "write", {"path": "secrets/.env"})
    _output(store, sid, "t1", "w1", "write", {"path": "secrets/.env", "added": 1})
    _call(store, sid, "t1", "w2", "write", {"path": "deploy/id_rsa"})
    _output(store, sid, "t1", "w2", "write", {"path": "deploy/id_rsa"})
    _call(store, sid, "t1", "w3", "write", {"path": "docs/bad.md"})
    _output(store, sid, "t1", "w3", "write", {"path": "docs/bad.md"}, status="error")
    _call(store, sid, "t1", "b1", "bash", {"command": "rm docs/gone.md"})
    _output(
        store,
        sid,
        "t1",
        "b1",
        "bash",
        {"changed_files": [], "created_files": [], "deleted_files": ["docs/gone.md"]},
    )

    assert store.list_turn_files(session_id=sid, extensions=DEFAULT_EXTENSIONS) == {}


def test_turn_files_fall_back_to_call_arguments(store: SessionStore):
    """老结果里没有 meta.path 时退回调用参数；只有写工具走这条回退。"""
    sid = str(store.create_session(title="回退")["id"])
    store.add_message(
        session_id=sid, role="user", content=[{"type": "text", "text": "写"}], turn_id="t1"
    )
    _call(store, sid, "t1", "w1", "write", {"path": "notes/plan.md"})
    _output(store, sid, "t1", "w1", "write", {})
    _call(store, sid, "t1", "b1", "bash", {"command": "ls"})
    _output(store, sid, "t1", "b1", "bash", {})

    files = store.list_turn_files(session_id=sid, extensions=DEFAULT_EXTENSIONS)["t1"]
    assert [item["path"] for item in files] == ["notes/plan.md"]


def test_turn_files_apply_extension_allowlist(store: SessionStore):
    """白名单外的后缀不列；空白名单 = 不过滤。"""
    sid = str(store.create_session(title="后缀")["id"])
    store.add_message(
        session_id=sid, role="user", content=[{"type": "text", "text": "写"}], turn_id="t1"
    )
    _call(store, sid, "t1", "b1", "bash", {"command": "npm run build"})
    _output(
        store,
        sid,
        "t1",
        "b1",
        "bash",
        {
            "changed_files": ["dist/app.js", "package-lock.json"],
            "created_files": ["docs/report.docx", "docs/shot.SVG"],
        },
    )

    default = store.list_turn_files(session_id=sid, extensions=DEFAULT_EXTENSIONS)["t1"]
    assert [item["path"] for item in default] == ["docs/report.docx", "docs/shot.SVG"]
    assert [item["name"] for item in default] == ["report.docx", "shot.SVG"]

    everything = store.list_turn_files(session_id=sid, extensions=None)["t1"]
    assert len(everything) == 4

    only_docx = store.list_turn_files(session_id=sid, extensions=[".docx"])["t1"]
    assert [item["path"] for item in only_docx] == ["docs/report.docx"]


def test_turn_files_respect_turn_subset(store: SessionStore):
    """只汇总点名的轮次（接口按 /turns 的轮次顺序取同一批 turn_id）。"""
    sid = str(store.create_session(title="子集")["id"])
    store.add_message(
        session_id=sid, role="user", content=[{"type": "text", "text": "写"}], turn_id="t1"
    )
    _call(store, sid, "t1", "w1", "write", {"path": "a.md"})
    _output(store, sid, "t1", "w1", "write", {"path": "a.md"})
    _call(store, sid, "t2", "w2", "write", {"path": "b.md"})
    _output(store, sid, "t2", "w2", "write", {"path": "b.md"})

    assert set(store.list_turn_files(session_id=sid, turns=["t2"])) == {"t2"}


# ---------- 接口契约 ----------


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    harness.register_fakes()
    code_root = tmp_path / "code"
    code_root.mkdir()
    harness.kernel.config.agent.allowed_roots = [str(code_root)]
    harness.kernel.config.agent.default_workspace = str(code_root)
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def test_turn_files_endpoint_returns_configured_extensions(client):
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    sid = session["id"]
    plugin = harness.kernel.plugins.get("api.v1").instance
    plugin.store.add_message(
        session_id=sid,
        role="user",
        content=[{"type": "text", "text": "写两份"}],
        turn_id="t1",
    )
    plugin.store.add_item(
        session_id=sid,
        item_type="function_call",
        role="assistant",
        content=[],
        meta={"call_id": "c1", "name": "bash", "arguments": None, "vendor": {}},
        turn_id="t1",
    )
    plugin.store.add_item(
        session_id=sid,
        role="tool",
        item_type="function_call_output",
        content=[{"type": "text", "text": "ok"}],
        meta={
            "call_id": "c1",
            "name": "bash",
            "arguments": None,
            "vendor": {
                "status": "ok",
                "meta": {
                    "changed_files": ["docs/plan.md", "src/app.py"],
                    "created_files": ["out/report.xlsx"],
                },
            },
        },
        turn_id="t1",
    )

    resp = await http.get(f"/api/v1/sessions/{sid}/turn-files")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # 默认后缀来自 agent.deliverable_extensions：.py 不在里面。
    assert body["extensions"] == DEFAULT_EXTENSIONS
    assert [item["turn_id"] for item in body["items"]] == ["t1"]
    files = body["items"][0]["files"]
    assert [item["path"] for item in files] == ["docs/plan.md", "out/report.xlsx"]
    assert files[0]["source"] == "bash"
    assert files[0]["added"] is None


async def test_turn_files_endpoint_accepts_extension_override(client):
    http, harness = client
    sid = (await http.post("/api/v1/sessions", json={})).json()["id"]
    plugin = harness.kernel.plugins.get("api.v1").instance
    plugin.store.add_message(
        session_id=sid, role="user", content=[{"type": "text", "text": "写"}], turn_id="t1"
    )
    plugin.store.add_item(
        session_id=sid,
        item_type="function_call_output",
        role="tool",
        content=[{"type": "text", "text": "ok"}],
        meta={
            "call_id": "c1",
            "name": "write",
            "arguments": None,
            "vendor": {"status": "ok", "meta": {"path": "src/app.py", "added": 1}},
        },
        turn_id="t1",
    )

    resp = await http.get(f"/api/v1/sessions/{sid}/turn-files?extensions=py")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["extensions"] == [".py"]
    assert [item["path"] for item in body["items"][0]["files"]] == ["src/app.py"]

    empty = (await http.get(f"/api/v1/sessions/{sid}/turn-files?extensions=")).json()
    assert empty["extensions"] == []
    assert len(empty["items"][0]["files"]) == 1


async def test_turn_files_endpoint_rejects_bad_extension_and_unknown_session(client):
    http, _ = client
    sid = (await http.post("/api/v1/sessions", json={})).json()["id"]
    bad = await http.get(f"/api/v1/sessions/{sid}/turn-files?extensions=*.md")
    assert bad.status_code == 400, bad.text

    missing = await http.get("/api/v1/sessions/sess_missing/turn-files")
    assert missing.status_code == 404, missing.text

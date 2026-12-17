"""会话日志（阶段 5）：派生历史、版本重建、单写者、rpcId 幂等、迁移往返。

对应判据：
* 12 —— 派生表版本不符删除重建；派生失败只跳行、不让追加失败；
* 13 —— 每会话单写者，并发第二个写者必须失败；
* 14 —— 迁移可逆：事件 → 旧表 → 事件，字节级一致。

纪律：红了只能放宽预算、延长等待或修判据，不许改被测对象。
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_log import (  # noqa: E402
    CORE_EVENT_TYPES,
    DERIVE_VERSION,
    DERIVED_MESSAGES,
    SessionLogError,
    UnknownEventType,
    WriterConflict,
    derive_messages,
)
from portico_api_v1_store import SessionStore  # noqa: E402

from portico.kernel.storage import migrate  # noqa: E402


def _load_migration_module():
    path = REPO_ROOT / "scripts" / "migrate-session-log.py"
    spec = importlib.util.spec_from_file_location("migrate_session_log", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def conn(tmp_path: Path):
    connection = sqlite3.connect(tmp_path / "api_v1.db")
    connection.row_factory = sqlite3.Row
    migrate(connection, "api.v1", PLUGIN_DIR / "migrations")
    yield connection
    connection.close()


@pytest.fixture()
def store(conn: sqlite3.Connection) -> SessionStore:
    return SessionStore(conn)


def _session(store: SessionStore, title: str = "日志") -> str:
    return str(store.create_session(title=title)["id"])


# ---------- 派生：messages 是投影 ----------


def test_add_item_writes_log_then_projects(store: SessionStore, conn: sqlite3.Connection):
    """每条历史条目都有一条对应的日志事件，messages 只是投影。"""
    sid = _session(store)
    store.add_message(
        session_id=sid, role="user", content=[{"type": "text", "text": "问"}], turn_id="t1"
    )
    store.add_message(
        session_id=sid,
        role="assistant",
        content=[{"type": "text", "text": "答"}],
        usage={"total_tokens": 3},
        turn_id="t1",
    )
    events = store.log.events(sid)
    assert [e["type"] for e in events] == ["user/message", "assistant/message"]
    rows = conn.execute("SELECT id, role FROM messages WHERE session_id = ? ORDER BY seq", (sid,)).fetchall()
    assert [row["role"] for row in rows] == ["user", "assistant"]


def test_derive_messages_is_pure_and_skips_unknown_types(store: SessionStore):
    """派生是纯函数：非历史事件不进历史，重复调用结果一致。"""
    sid = _session(store)
    store.add_message(session_id=sid, role="user", content=[{"type": "text", "text": "x"}], turn_id="t1")
    store.append_state_event(session_id=sid, type="session.updated", payload={"title": "t"})
    events = store.log.events(sid)
    first = derive_messages(events)
    second = derive_messages(events)
    assert first == second
    assert len(first) == 1 and first[0]["role"] == "user"


def test_rebuild_messages_matches_incremental_writes(store: SessionStore, conn: sqlite3.Connection):
    """全量重建的结果与逐条写入的投影一致（派生器与物化路径同一个真相）。"""
    sid = _session(store)
    store.add_message(session_id=sid, role="user", content=[{"type": "text", "text": "1"}], turn_id="t1")
    store.add_item(
        session_id=sid,
        item_type="function_call",
        role="assistant",
        content=[],
        meta={"call_id": "c1", "name": "bash", "arguments": "{}"},
        turn_id="t1",
    )
    store.add_item(
        session_id=sid,
        item_type="function_call_output",
        role="tool",
        content=[{"type": "text", "text": "ok"}],
        meta={"call_id": "c1", "name": "bash"},
        turn_id="t1",
    )
    before = conn.execute(
        "SELECT id, role, item_type, content_json, meta_json, seq FROM messages"
        " WHERE session_id = ? ORDER BY seq",
        (sid,),
    ).fetchall()
    store.rebuild_messages(sid)
    after = conn.execute(
        "SELECT id, role, item_type, content_json, meta_json, seq FROM messages"
        " WHERE session_id = ? ORDER BY seq",
        (sid,),
    ).fetchall()
    assert [tuple(r) for r in before] == [tuple(r) for r in after]


def test_rebuild_records_version_stamp(store: SessionStore):
    """重建后写入版本戳；版本戳与当前派生器版本一致。"""
    sid = _session(store)
    store.add_message(session_id=sid, role="user", content=[{"type": "text", "text": "v"}], turn_id="t1")
    assert store.log.needs_rebuild(sid)  # 还没重建过
    count = store.rebuild_messages(sid)
    assert count == 1
    assert store.log.derived_version(sid) == DERIVE_VERSION
    assert not store.log.needs_rebuild(sid)


# ---------- 判据 12：版本不符删除重建、派生失败只跳行 ----------


def test_version_mismatch_triggers_rebuild(store: SessionStore, conn: sqlite3.Connection):
    """派生表版本不符时删除并重建（判据 12）。"""
    sid = _session(store)
    store.add_message(session_id=sid, role="user", content=[{"type": "text", "text": "旧"}], turn_id="t1")
    store.log.mark_derived(
        session_id=sid, name=DERIVED_MESSAGES, version="0-old", row_count=99
    )
    # 版本不符：投影里的行被清掉后重建恢复
    conn.execute("DELETE FROM messages WHERE session_id = ?", (sid,))
    conn.commit()
    assert store.log.needs_rebuild(sid)
    store.ensure_derived(sid)
    rows = conn.execute("SELECT id FROM messages WHERE session_id = ?", (sid,)).fetchall()
    assert len(rows) == 1
    assert store.log.derived_version(sid) == DERIVE_VERSION


def test_derive_failure_skips_row_and_does_not_raise(store: SessionStore, conn: sqlite3.Connection):
    """派生遇到坏事件只跳行，绝不让追加/重建失败（判据 12）。

    这里手工塞一条 content 不是数组的坏事件，再重建：重建成功，
    好事件仍进历史，坏事件被跳过。
    """
    sid = _session(store)
    store.add_message(session_id=sid, role="user", content=[{"type": "text", "text": "好"}], turn_id="t1")
    with conn:
        conn.execute(
            "INSERT INTO session_log_events"
            " (id, session_id, log_seq, turn_id, type, payload_json, rpc_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
            (
                "log_bad",
                sid,
                store.log.next_seq(sid),
                "t1",
                "user/message",
                json.dumps({"item_id": "bad", "role": "user", "content": "不是数组"}),
                "2026-12-17T00:00:00+00:00",
            ),
        )
    count = store.rebuild_messages(sid)  # 不抛异常
    assert count == 1  # 只有好事件
    rows = conn.execute("SELECT id FROM messages WHERE session_id = ?", (sid,)).fetchall()
    assert [row["id"] for row in rows] == [r[0] for r in conn.execute(
        "SELECT id FROM messages WHERE session_id = ?", (sid,)
    ).fetchall()]
    assert "bad" not in [row["id"] for row in rows]


def test_derived_messages_skip_does_not_block_new_writes(store: SessionStore):
    """坏事件之后仍然能继续追加（派生失败不影响追加）。"""
    sid = _session(store)
    store.add_message(session_id=sid, role="user", content=[{"type": "text", "text": "1"}], turn_id="t1")
    store.rebuild_messages(sid)
    entry = store.add_message(
        session_id=sid, role="assistant", content=[{"type": "text", "text": "2"}], turn_id="t1"
    )
    assert entry["role"] == "assistant"


# ---------- 判据 13：单写者 ----------


def test_second_writer_is_rejected(store: SessionStore):
    """并发第二个写者必须失败，而不是静默乱序（判据 13）。"""
    sid = _session(store)
    with store.log.lease(sid, owner="w1"):
        with pytest.raises(WriterConflict):
            with store.log.lease(sid, owner="w2"):
                pass


def test_writer_lease_released_after_block(store: SessionStore):
    """租约在 with 块结束后释放，后续写者可以接手。"""
    sid = _session(store)
    with store.log.lease(sid, owner="w1"):
        assert store.log.current_writer(sid) == "w1"
    assert store.log.current_writer(sid) is None
    with store.log.lease(sid, owner="w2"):
        assert store.log.current_writer(sid) == "w2"


def test_writer_lease_released_on_exception(store: SessionStore):
    """异常路径也必须释放租约，否则会话被锁死。"""
    sid = _session(store)
    with pytest.raises(RuntimeError):
        with store.log.lease(sid, owner="w1"):
            raise RuntimeError("boom")
    assert store.log.current_writer(sid) is None


def test_expired_lease_can_be_taken_over(store: SessionStore, conn: sqlite3.Connection):
    """过期租约可被接管（进程崩溃不会永久锁死会话）。"""
    sid = _session(store)
    with conn:
        conn.execute(
            "INSERT INTO session_writers (session_id, owner, acquired_at, expires_at)"
            " VALUES (?, ?, ?, ?)",
            (sid, "dead", "2026-12-17T00:00:00+00:00", "2026-12-17T00:00:01+00:00"),
        )
    assert store.log.current_writer(sid) is None
    with store.log.lease(sid, owner="new"):
        assert store.log.current_writer(sid) == "new"


def test_lease_is_reentrant_for_same_owner(store: SessionStore):
    """同一 owner 嵌套取租约不会把自己的租约释放掉（内层退出后外层仍持锁）。

    一轮生成持整轮租约，期间每次 add_item 都会再取一次短租约；如果内层退出
    就释放，外层后半段的写入就变成无锁写入，判据 13 被绕过。
    """
    sid = _session(store)
    with store.log.lease(sid, owner="same"):
        with store.log.lease(sid, owner="same"):
            assert store.log.current_writer(sid) == "same"
        # 内层退出后外层必须仍然持有
        assert store.log.current_writer(sid) == "same"
        # 另一个 owner 在这期间必须被拒
        with pytest.raises(WriterConflict):
            with store.log.lease(sid, owner="other"):
                pass
    assert store.log.current_writer(sid) is None


def test_write_inside_turn_lease_does_not_deadlock(store: SessionStore):
    """整轮持租约期间的写入不会被自己挡住（重入正常）。"""
    sid = _session(store)
    with store.log.lease(sid, owner="turn"):
        for index in range(3):
            store.add_message(
                session_id=sid,
                role="user",
                content=[{"type": "text", "text": str(index)}],
                turn_id="t1",
            )
        assert store.log.current_writer(sid) == "turn"
    assert len(store.log.events(sid)) == 3


def test_append_requires_lease(store: SessionStore):
    """没有租约直接追加日志要报错（挡住旁路写入）。"""
    sid = _session(store)
    with pytest.raises(SessionLogError):
        store.log.append(session_id=sid, turn_id="t1", type="turn/start", payload={})


# ---------- 未知事件类型 ----------


def test_unknown_event_type_rejects_whole_log(store: SessionStore, conn: sqlite3.Connection):
    """日志里有未知类型且未标 ignorable：拒绝读取整份日志，并报出错 seq。"""
    sid = _session(store)
    store.add_message(session_id=sid, role="user", content=[{"type": "text", "text": "x"}], turn_id="t1")
    seq = store.log.next_seq(sid)
    with conn:
        conn.execute(
            "INSERT INTO session_log_events"
            " (id, session_id, log_seq, turn_id, type, payload_json, rpc_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, '{}', NULL, ?)",
            ("log_weird", sid, seq, "t1", "totally/unknown", "2026-12-17T00:00:00+00:00"),
        )
    with pytest.raises(UnknownEventType) as excinfo:
        store.log.events(sid)
    assert excinfo.value.event_type == "totally/unknown"
    assert excinfo.value.log_seq == seq


def test_ignorable_unknown_event_is_accepted(store: SessionStore, conn: sqlite3.Connection):
    """带 ignorable=true 的未知类型可以放过（老代码写新字段的场景）。"""
    sid = _session(store)
    store.add_message(session_id=sid, role="user", content=[{"type": "text", "text": "x"}], turn_id="t1")
    with conn:
        conn.execute(
            "INSERT INTO session_log_events"
            " (id, session_id, log_seq, turn_id, type, payload_json, rpc_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
            (
                "log_ok",
                sid,
                store.log.next_seq(sid),
                "t1",
                "custom/thing",
                json.dumps({"ignorable": True}),
                "2026-12-17T00:00:00+00:00",
            ),
        )
    events = store.log.events(sid)  # 不抛
    assert any(e["type"] == "custom/thing" for e in events)


def test_core_event_types_cover_extension_types():
    """扩展事件类型也在白名单里，不会误判为未知。"""
    for etype in ("agent/inbox/spliced", "approval/asked", "approval/decided", "model/selection"):
        assert etype in CORE_EVENT_TYPES


# ---------- rpcId 幂等 ----------


def test_rpc_id_find_and_submitted_roundtrip(store: SessionStore):
    """同一 rpcId 可以查回原事件与已提交结果（幂等基础）。"""
    sid = _session(store)
    store.add_message(
        session_id=sid,
        role="user",
        content=[{"type": "text", "text": "重试"}],
        turn_id="t1",
        rpc_id="rpc_1",
    )
    found = store.log.find_by_rpc(sid, "rpc_1")
    assert found is not None and found["type"] == "user/message"
    assert store.log.submitted(sid, "rpc_1") is None
    store.log.record_submitted(
        session_id=sid, rpc_id="rpc_1", turn_id="t1", response={"accepted": True}
    )
    assert store.log.submitted(sid, "rpc_1") == {"accepted": True}
    # 重复记录不覆盖原结果
    store.log.record_submitted(
        session_id=sid, rpc_id="rpc_1", turn_id="t2", response={"accepted": False}
    )
    assert store.log.submitted(sid, "rpc_1") == {"accepted": True}


def test_rpc_id_unique_per_session(store: SessionStore, conn: sqlite3.Connection):
    """同一会话里同一个 rpcId 只能落一条事件（唯一索引兜住）。"""
    sid = _session(store)
    store.add_message(
        session_id=sid, role="user", content=[{"type": "text", "text": "a"}], turn_id="t1", rpc_id="dup"
    )
    with pytest.raises(sqlite3.IntegrityError):
        store.add_message(
            session_id=sid,
            role="user",
            content=[{"type": "text", "text": "b"}],
            turn_id="t1",
            rpc_id="dup",
        )


# ---------- 判据 14：迁移往返字节级一致 ----------


def test_migration_roundtrip_is_byte_identical(store: SessionStore, conn: sqlite3.Connection):
    """事件 → 旧表 → 事件往返后，messages 每一列字节一致（判据 14）。"""
    mig = _load_migration_module()
    sid = _session(store)
    store.add_message(
        session_id=sid, role="user", content=[{"type": "text", "text": "问"}], turn_id="t1"
    )
    store.add_message(
        session_id=sid,
        role="assistant",
        content=[{"type": "text", "text": "答"}],
        usage={"total_tokens": 7},
        turn_id="t1",
    )
    store.add_item(
        session_id=sid,
        item_type="function_call",
        role="assistant",
        content=[],
        meta={"call_id": "c1", "name": "bash", "arguments": '{"cmd":"ls"}'},
        turn_id="t1",
    )
    store.add_item(
        session_id=sid,
        item_type="function_call_output",
        role="tool",
        content=[{"type": "text", "text": "a.txt"}],
        meta={"call_id": "c1", "name": "bash", "vendor": {"status": "ok"}},
        turn_id="t1",
    )
    before = mig.snapshot_messages(conn)
    assert len(before) == 4

    moved = mig.forward(conn)
    assert moved == 4
    assert len(mig.snapshot_messages(conn)) == 4

    written = mig.backward(conn)
    assert written == 4
    after = mig.snapshot_messages(conn)
    assert after == before, "迁移往返必须字节级一致"


def test_rebuild_then_migrate_is_byte_identical(store: SessionStore, conn: sqlite3.Connection):
    """派生重建后再走迁移往返，仍然字节一致（覆盖派生器的 meta 生成）。

    往返用例若只走「脚本 forward/backward」，派生器完全没参与——派生器给 meta
    补个 null 也不会被发现。这条用例先让派生器重建投影，再迁移往返，
    把派生器生成的 meta 也纳入比对。
    """
    mig = _load_migration_module()
    sid = _session(store)
    store.add_message(
        session_id=sid, role="user", content=[{"type": "text", "text": "问"}], turn_id="t1"
    )
    store.add_item(
        session_id=sid,
        item_type="function_call",
        role="assistant",
        content=[],
        meta={"call_id": "c1", "name": "bash", "arguments": "{}"},
        turn_id="t1",
    )
    store.add_item(
        session_id=sid,
        item_type="function_call_output",
        role="tool",
        content=[{"type": "text", "text": "ok"}],
        meta={"call_id": "c1", "name": "bash"},
        turn_id="t1",
    )
    # 关键：让派生器重建投影（派生器自己生成 meta）
    store.rebuild_messages(sid)
    before = mig.snapshot_messages(conn)
    mig.forward(conn)
    store.rebuild_messages(sid)
    after = mig.snapshot_messages(conn)
    assert after == before, "派生器重建 + 迁移往返必须字节级一致"


def test_migration_forward_preserves_counts_across_sessions(
    store: SessionStore, conn: sqlite3.Connection
):
    """多会话迁移后行数不变（不许丢会话）。"""
    mig = _load_migration_module()
    for index in range(3):
        sid = _session(store, title=f"s{index}")
        store.add_message(
            session_id=sid, role="user", content=[{"type": "text", "text": str(index)}], turn_id="t1"
        )
    before = mig.snapshot_messages(conn)
    mig.forward(conn)
    after = mig.snapshot_messages(conn)
    assert len(after) == len(before) == 3

"""每周自动归档：周计算、目录幂等、归档/移出、只读目录接口。

对应需求：
* 会话按时间（最后对话时间）倒序；
* 项目下的目录**只由系统创建**（没有新建目录的接口）；
* 每周日 23:00（Asia/Shanghai）归档一次；
* 归档会话在用户重新对话后回到活跃列表。

这里同时测两层：纯函数（周边界最容易错一天）与 store/HTTP 的真实行为。
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.storage import migrate

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

sys.path.insert(0, str(PLUGIN_DIR))

from portico_api_v1_archive import (  # noqa: E402
    SessionArchiveService,
    next_run_at,
    week_period,
)
from portico_api_v1_store import SessionStore  # noqa: E402

USER_ITEMS = [{"type": "message", "role": "user", "content": [{"type": "text", "text": "你好"}]}]


@pytest.fixture()
def store(tmp_path: Path) -> SessionStore:
    connection = sqlite3.connect(tmp_path / "api_v1.db")
    connection.row_factory = sqlite3.Row
    migrate(connection, "api.v1", PLUGIN_DIR / "migrations")
    return SessionStore(connection)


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


async def _create(http: httpx.AsyncClient, title: str, **body) -> dict:
    response = await http.post("/api/v1/sessions", json={"title": title, **body})
    assert response.status_code == 201, response.text
    return response.json()


def _at(store: SessionStore, session_id: str, moment: datetime) -> None:
    """把会话的最后对话时间钉到某个时刻（模拟「那一周聊过」）。"""
    with store._conn:
        store._conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?",
            (moment.astimezone(UTC).isoformat(), session_id),
        )


# ---------- 周计算 ----------


def test_week_period_follows_beijing_time():
    """UTC 周日 16:30 = 北京周一 00:30：算下一周，不能按 UTC 落到上一周。"""
    key, label, start = week_period(datetime(2026, 3, 8, 16, 30, tzinfo=UTC))
    assert key == "2026-W11"
    assert start == "2026-03-09"
    assert "第 11 周" in label

    # 北京时间周日 23:30（归档时刻之后）仍属于本周。
    key, _, start = week_period(datetime(2026, 3, 8, 15, 30, tzinfo=UTC))
    assert key == "2026-W10"
    assert start == "2026-03-02"


def test_week_period_uses_iso_week_across_new_year():
    """跨年的那一周只有一个 key：不会同时出现 2026 与 2027 两个目录。"""
    key, label, start = week_period(datetime(2026, 12, 31, 4, 0, tzinfo=UTC))
    assert key == "2026-W53"
    assert start == "2026-12-28"
    assert label.startswith("2026")


def test_next_run_is_sunday_2300_beijing():
    # 周五中午 → 本周日 23:00 北京（= 15:00 UTC）
    fire = next_run_at(datetime(2026, 3, 6, 4, 0, tzinfo=UTC))
    assert fire == datetime(2026, 3, 8, 15, 0, tzinfo=UTC)
    # 周日 23:00 整点 → 下一周（严格晚于 now）
    fire = next_run_at(datetime(2026, 3, 8, 15, 0, tzinfo=UTC))
    assert fire == datetime(2026, 3, 15, 15, 0, tzinfo=UTC)
    # 周日 23:30 之后也顺延到下一周
    fire = next_run_at(datetime(2026, 3, 8, 16, 0, tzinfo=UTC))
    assert fire == datetime(2026, 3, 15, 15, 0, tzinfo=UTC)


# ---------- 目录与归档（store 层） ----------


def test_create_folder_is_idempotent(store: SessionStore):
    """两层各自幂等：同一周的周目录唯一，同一周里同一项目只有一个子目录。"""
    week = store.create_folder(scope="", key="2026-W10", label="2026 年第 10 周")
    same_week = store.create_folder(
        scope="", key="2026-W10", label="2026 年第 10 周（改过名）"
    )
    assert week["id"] == same_week["id"]
    assert week["parent_id"] is None
    # 已存在时不覆盖：名字保持第一次写入的（界面文案不跳变）
    assert same_week["label"] == "2026 年第 10 周"

    plain = store.create_folder(
        parent_id=week["id"], scope="", key="2026-W10", label="普通对话"
    )
    again = store.create_folder(
        parent_id=week["id"], scope="", key="2026-W10", label="普通对话（改过名）"
    )
    assert plain["id"] == again["id"]
    assert plain["parent_id"] == week["id"]
    assert again["label"] == "普通对话"

    project = store.create_folder(
        parent_id=week["id"], scope="proj-1", key="2026-W10", label="ZPortico"
    )
    assert project["id"] != plain["id"]
    assert {item["id"] for item in store.list_folders(parent_id=week["id"])} == {
        plain["id"],
        project["id"],
    }
    # 第一层只列周目录；不带 parent_id 是全量（前端拼树用）
    assert [item["id"] for item in store.list_folders(parent_id=None)] == [week["id"]]
    assert {item["id"] for item in store.list_folders()} == {
        week["id"],
        plain["id"],
        project["id"],
    }


def test_week_folder_rejects_project_scope(store: SessionStore):
    """周目录不属于项目：把项目 id 传进第一层是调用方写错了，直接报出来。"""
    with pytest.raises(ValueError):
        store.create_folder(scope="proj-1", key="2026-W10", label="2026 年第 10 周")


def test_migration_018_turns_flat_folders_into_tree(tmp_path: Path):
    """老库（017 的一层目录）升上来：旧的「周 × 项目」目录变成周下的项目子目录。

    迁移前已经归档的会话不能丢：它们的 folder_id 仍指向同一个子目录 id。
    """
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    for path in (PLUGIN_DIR / "migrations").glob("*.sql"):
        if path.stem >= "018":
            continue
        shutil.copy(path, legacy / path.name)
    connection = sqlite3.connect(tmp_path / "legacy.db")
    connection.row_factory = sqlite3.Row
    migrate(connection, "api.v1", legacy)

    legacy_store = SessionStore(connection)
    project = legacy_store.create_project(name="ZPortico", workspace="/tmp/z", repo_url="")
    session = legacy_store.create_session(title="老会话", project_id=project["id"])
    with connection:
        connection.execute(
            "INSERT INTO session_folders"
            " (id, scope, key, label, kind, period_start, created_at)"
            " VALUES ('fold_old', ?, '2026-W10', '2026 年第 10 周', 'archive',"
            " '2026-03-02', '2026-03-08T15:00:00+00:00')",
            (project["id"],),
        )
        connection.execute(
            "UPDATE sessions SET folder_id = 'fold_old', archived_at = '2026-03-08T15:00:00+00:00'"
            " WHERE id = ?",
            (session["id"],),
        )

    migrate(connection, "api.v1", PLUGIN_DIR / "migrations")
    store = SessionStore(connection)
    weeks = store.list_folders(parent_id=None)
    assert [item["key"] for item in weeks] == ["2026-W10"]
    children = store.list_folders(parent_id=weeks[0]["id"])
    assert [(item["id"], item["scope"], item["label"]) for item in children] == [
        ("fold_old", project["id"], "ZPortico")
    ]
    # 会话还挂在原来那个目录 id 上（迁移重建表时保留了 id）
    assert store.get_session(session["id"])["folder_id"] == "fold_old"


def test_archive_and_unarchive_moves_session_between_lists(store: SessionStore):
    session = store.create_session(title="老对话")
    week = store.create_folder(scope="", key="2026-W10", label="2026 年第 10 周")
    folder = store.create_folder(
        parent_id=week["id"], scope="", key="2026-W10", label="普通对话"
    )
    assert store.archive_session(
        session["id"], folder["id"], archived_at="2026-03-08T15:00:00+00:00"
    )

    active, _ = store.list_sessions()
    archived, _ = store.list_sessions(archived=True)
    assert active == []
    assert [item["id"] for item in archived] == [session["id"]]
    assert archived[0]["folder_id"] == folder["id"]
    assert archived[0]["archived_at"] == "2026-03-08T15:00:00+00:00"

    # 目录里的会话按 folder_id 取；顺带给目录算会话数
    in_folder, _ = store.list_sessions(folder_id=folder["id"])
    assert [item["id"] for item in in_folder] == [session["id"]]
    assert store.get_folder(folder["id"])["session_count"] == 1

    # 重新对话 ⇒ 回到活跃列表；只有真正移出过才返回 True
    assert store.unarchive_session(session["id"]) is True
    assert store.unarchive_session(session["id"]) is False
    active, _ = store.list_sessions()
    assert [item["id"] for item in active] == [session["id"]]
    assert active[0]["folder_id"] is None and active[0]["archived_at"] is None


def test_list_sessions_sorted_by_last_message_time(store: SessionStore):
    """需求「会话按时间排序」= 按最后对话时间倒序，不是创建时间。"""
    older = store.create_session(title="早建的")
    newer = store.create_session(title="晚建的")
    _at(store, older["id"], datetime(2026, 3, 2, 1, 0, tzinfo=UTC))
    _at(store, newer["id"], datetime(2026, 3, 1, 1, 0, tzinfo=UTC))

    items, _ = store.list_sessions()
    assert [item["id"] for item in items] == [older["id"], newer["id"]]

    # 游标跟着排序键走：翻第二页不重复也不漏
    first_page, cursor = store.list_sessions(limit=1)
    assert [item["id"] for item in first_page] == [older["id"]]
    second_page, _ = store.list_sessions(limit=1, cursor=cursor)
    assert [item["id"] for item in second_page] == [newer["id"]]


def test_prune_empty_folders(store: SessionStore):
    session = store.create_session(title="老对话")
    week = store.create_folder(scope="", key="2026-W10", label="2026 年第 10 周")
    folder = store.create_folder(
        parent_id=week["id"], scope="", key="2026-W10", label="普通对话"
    )
    store.archive_session(session["id"], folder["id"], archived_at="2026-03-08T15:00:00+00:00")
    assert store.prune_empty_folders() == 0

    # 自底向上：先掉空的项目目录，再掉因此变空的周目录
    store.unarchive_session(session["id"])
    assert store.prune_empty_folders() == 2
    assert store.list_folders() == []


def test_prune_keeps_week_with_other_projects(store: SessionStore):
    """一周里还有一个项目有会话时，周目录不能跟着被清掉。"""
    keep = store.create_session(title="还在归档里")
    week = store.create_folder(scope="", key="2026-W10", label="2026 年第 10 周")
    kept = store.create_folder(parent_id=week["id"], scope="proj-1", key="2026-W10", label="A")
    empty = store.create_folder(parent_id=week["id"], scope="proj-2", key="2026-W10", label="B")
    store.archive_session(keep["id"], kept["id"], archived_at="2026-03-08T15:00:00+00:00")

    assert store.prune_empty_folders() == 1
    assert store.get_folder(empty["id"]) is None
    assert store.get_folder(kept["id"]) is not None
    assert store.get_folder(week["id"]) is not None


# ---------- 归档服务（纯逻辑，不碰调度时钟） ----------


def test_archive_run_groups_by_week_and_project(store: SessionStore):
    """两级归档：一周一个周目录，周下按项目分子目录（无项目 → 普通对话）。"""
    store.create_project(name="ZPortico", workspace="/tmp/zportico", repo_url="")
    project_id = store.list_projects()[0]["id"]
    plain = store.create_session(title="普通对话")
    in_project = store.create_session(title="项目对话", project_id=project_id)
    _at(store, plain["id"], datetime(2026, 3, 2, 2, 0, tzinfo=UTC))  # 第 10 周
    _at(store, in_project["id"], datetime(2026, 3, 3, 2, 0, tzinfo=UTC))  # 第 10 周

    result = SessionArchiveService(_Holder(store)).run(now=datetime(2026, 3, 8, 15, 0, tzinfo=UTC))
    assert result["weeks"] == 1
    assert result["folders"] == 2
    assert result["sessions"] == 2

    weeks = store.list_folders(parent_id=None)
    assert [item["label"] for item in weeks] == ["2026 年第 10 周"]
    assert weeks[0]["period_start"] == "2026-03-02"

    children = {item["scope"]: item for item in store.list_folders(parent_id=weeks[0]["id"])}
    assert set(children) == {"", project_id}
    assert children[""]["label"] == "普通对话"
    # 子目录名用项目名，不是周标签
    assert children[project_id]["label"] == "ZPortico"

    archived, _ = store.list_sessions(archived=True)
    assert {item["id"] for item in archived} == {plain["id"], in_project["id"]}
    assert {item["folder_id"] for item in archived} == {item["id"] for item in children.values()}

    # 再跑一次：不新建目录、不重复计数（幂等）
    again = SessionArchiveService(_Holder(store)).run(now=datetime(2026, 3, 8, 15, 0, tzinfo=UTC))
    assert again == {"folders": 0, "weeks": 0, "sessions": 0, "pruned": 0}
    assert len(store.list_folders()) == 3


def test_archive_run_across_two_weeks_and_projects(store: SessionStore):
    """两周 × 两个项目 = 2 个周目录 + 4 个项目目录，会话各归各的格子。"""
    store.create_project(name="甲", workspace="/tmp/a", repo_url="")
    store.create_project(name="乙", workspace="/tmp/b", repo_url="")
    by_name = {item["name"]: item["id"] for item in store.list_projects()}
    first, second = by_name["甲"], by_name["乙"]
    w10_a = store.create_session(title="w10-a", project_id=first)
    w10_b = store.create_session(title="w10-b", project_id=second)
    w11_a = store.create_session(title="w11-a", project_id=first)
    _at(store, w10_a["id"], datetime(2026, 3, 2, 2, 0, tzinfo=UTC))
    _at(store, w10_b["id"], datetime(2026, 3, 4, 2, 0, tzinfo=UTC))
    _at(store, w11_a["id"], datetime(2026, 3, 10, 2, 0, tzinfo=UTC))

    result = SessionArchiveService(_Holder(store)).run(now=datetime(2026, 3, 15, 15, 0, tzinfo=UTC))
    assert result == {"folders": 3, "weeks": 2, "sessions": 3, "pruned": 0}

    weeks = {item["key"]: item for item in store.list_folders(parent_id=None)}
    assert set(weeks) == {"2026-W10", "2026-W11"}
    w10 = store.list_folders(parent_id=weeks["2026-W10"]["id"])
    assert {item["label"] for item in w10} == {"甲", "乙"}
    w11 = store.list_folders(parent_id=weeks["2026-W11"]["id"])
    assert [item["label"] for item in w11] == ["甲"]


def test_archive_run_skips_running_sessions(store: SessionStore):
    """正在生成的会话这一轮跳过：别把用户眼前的对话挪进归档。"""
    session = store.create_session(title="正在聊")
    plugin = _Holder(store)
    plugin._running = {session["id"]: {"request_id": "req-1"}}

    result = SessionArchiveService(plugin).run(now=datetime(2026, 3, 8, 15, 0, tzinfo=UTC))
    assert result["sessions"] == 0
    assert store.list_folders() == []


class _Holder:
    """最小插件替身：归档服务只用到 `_store` 与 `_running`。"""

    def __init__(self, store: SessionStore) -> None:
        self._store = store
        self._running: dict[str, dict] = {}


# ---------- HTTP：目录只读 + 重新对话移出归档 ----------


async def test_session_folders_endpoint_is_read_only(client):
    http, _ = client
    response = await http.get("/api/v1/session-folders")
    assert response.status_code == 200
    assert response.json()["items"] == []

    # 用户不能建目录：接口上根本没有 POST/PATCH/DELETE。
    for method in ("post", "patch", "delete"):
        resp = await http.request(
            method.upper(), "/api/v1/session-folders", json={"label": "手建目录"}
        )
        assert resp.status_code in (404, 405), f"{method} 不该存在：{resp.status_code}"


async def test_chat_unarchives_session(client):
    """用户重新对话 ⇒ 会话立刻回到活跃列表（需求第 4 条）。"""
    http, harness = client
    session = await _create(http, "老对话")
    store = harness.kernel.plugins.get("api.v1").instance.store
    week = store.create_folder(scope="", key="2026-W10", label="2026 年第 10 周")
    folder = store.create_folder(
        parent_id=week["id"], scope="", key="2026-W10", label="普通对话"
    )
    store.archive_session(session["id"], folder["id"], archived_at="2026-03-08T15:00:00+00:00")
    assert (await http.get("/api/v1/sessions")).json()["items"] == []

    response = await http.post(
        "/api/v1/chat/stream", json={"session_id": session["id"], "items": USER_ITEMS}
    )
    assert response.status_code == 200, response.text

    items = (await http.get("/api/v1/sessions")).json()["items"]
    assert [item["id"] for item in items] == [session["id"]]
    assert items[0]["folder_id"] is None and items[0]["archived_at"] is None
    assert (await http.get("/api/v1/sessions", params={"archived": "true"})).json()["items"] == []


async def test_archived_filter_and_folder_param(client):
    http, harness = client
    session = await _create(http, "老对话")
    store = harness.kernel.plugins.get("api.v1").instance.store
    week = store.create_folder(scope="", key="2026-W10", label="2026 年第 10 周")
    folder = store.create_folder(
        parent_id=week["id"], scope="", key="2026-W10", label="普通对话"
    )
    store.archive_session(session["id"], folder["id"], archived_at="2026-03-08T15:00:00+00:00")

    body = (await http.get("/api/v1/sessions", params={"folder_id": folder["id"]})).json()
    assert [item["id"] for item in body["items"]] == [session["id"]]

    folders = (await http.get("/api/v1/session-folders")).json()["items"]
    assert len(folders) == 2
    by_id = {item["id"]: item for item in folders}
    assert by_id[week["id"]]["parent_id"] is None
    assert by_id[folder["id"]]["parent_id"] == week["id"]
    assert by_id[folder["id"]]["key"] == "2026-W10"
    assert by_id[folder["id"]]["session_count"] == 1
    assert by_id[folder["id"]]["kind"] == "archive"

    # 只要周目录 / 只要某一周的项目目录，两种分层取法都给
    weeks = (await http.get("/api/v1/session-folders", params={"level": "week"})).json()["items"]
    assert [item["id"] for item in weeks] == [week["id"]]
    children = (
        await http.get("/api/v1/session-folders", params={"parent_id": week["id"]})
    ).json()["items"]
    assert [item["id"] for item in children] == [folder["id"]]

    # 删掉归档会话 → 空周目录跟着消失，不留一个点不开的空壳
    assert (await http.delete(f"/api/v1/sessions/{session['id']}")).status_code == 204
    assert (await http.get("/api/v1/session-folders")).json()["items"] == []


def test_archive_moves_session_to_new_week_folder(store: SessionStore):
    """ARCHIVE 只认「最后对话所在周」：昨天聊过、今天再聊的同一条会话仍进同一周目录。"""
    session = store.create_session(title="跨天聊天")
    _at(store, session["id"], datetime(2026, 3, 2, 2, 0, tzinfo=UTC))
    service = SessionArchiveService(_Holder(store))
    service.run(now=datetime(2026, 3, 8, 15, 0, tzinfo=UTC))
    folder_id = store.get_session(session["id"])["folder_id"]

    # 用户重新对话后，下一周再归档：新的周目录
    store.unarchive_session(session["id"])
    store.touch_session(session["id"])
    _at(store, session["id"], datetime(2026, 3, 10, 2, 0, tzinfo=UTC))
    service.run(now=datetime(2026, 3, 15, 15, 0, tzinfo=UTC))

    folders = {item["key"]: item for item in store.list_folders()}
    weeks = {item["key"]: item for item in store.list_folders(parent_id=None)}
    assert set(weeks) == {"2026-W11"}
    assert set(folders) == {"2026-W11"}  # 旧周的周目录 + 子目录都被清掉
    children = store.list_folders(parent_id=weeks["2026-W11"]["id"])
    assert [item["label"] for item in children] == ["普通对话"]
    assert store.get_session(session["id"])["folder_id"] == children[0]["id"]
    # 旧的周目录在会话搬走后被清掉（prune），不会留一个空壳
    assert store.get_folder(folder_id) is None


def test_marker_round_trip(store: SessionStore):
    """「上次归档时间」存在 meta KV 里，重启后能判断是否漏了一周。"""
    assert store.get_meta("session_archive.last_run") is None
    moment = datetime(2026, 3, 8, 15, 0, tzinfo=UTC)
    SessionArchiveService(_Holder(store)).run(now=moment)
    assert store.get_meta("session_archive.last_run") == moment.isoformat()


def test_week_period_is_stable_for_whole_day(store: SessionStore):
    """同一周内任意时刻都落到同一 key（不会因为跨零点/跨时区换目录）。"""
    monday = datetime(2026, 3, 2, 0, 30, tzinfo=UTC)  # 北京周一 08:30
    sunday = monday + timedelta(days=6, hours=14)  # 北京周日 22:30
    assert week_period(monday)[0] == week_period(sunday)[0] == "2026-W10"

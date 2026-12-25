"""会话日志：一份 append-only 真源 + 派生历史（DSH 对齐阶段 5）。

背景见 `docs/dsh-alignment-spec.md` §0、§2.1。要点：

* `session_log_events` 是**唯一真源**，`messages` 表降级为**可重建的派生投影**。
* `derive_messages()` 从事件派生模型历史，是历史的唯一来源；派生失败**只跳行**，
  绝不让追加失败（判据 12）。
* 派生器有版本戳（`DERIVE_VERSION`）：版本不符或缺失时删除重建（判据 12）。
* 每会话单写者：写日志前必须持有租约，第二个写者必须**失败**而不是静默乱序
  （判据 13）。租约带过期时间，进程崩溃可被接管。
* rpcId 幂等（阶段 3 的遗留项 ①）：同一会话内一个 rpcId 只落一次；重试直接
  返回原接受结果。

本模块只依赖 sqlite3，不 import 内核或插件，便于单测直接构造连接。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

LOGGER = logging.getLogger("portico.api_v1.session_log")

#: 派生器版本。`derive_messages()` 的输出形状一改就要 +1，打开会话时会全量重建。
#: 1：初版（user/message、assistant/message、tool/call、tool/result 四类）。
#: 2：回溯（`turn.rewound`）——被回溯轮次的历史事件不再进模型历史。
DERIVE_VERSION = "2"


def project_model_selection(
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    """把 `model/selection` 事件投影成「当前选了什么模型」（规格 §2.3）。

    投影结果只有两个字段，语义对齐 DSH：

    * `lastUsed`：最近一次真正发出去的选择（谁来回答）；
    * `pending`：请求头里有、但还没落定的选择。匹配的请求回包后清掉。

    这条记录**不进模型历史**——它描述的是「这一轮由谁来做」，不是模型看到的
    内容。混进历史会让模型以为自己说过这些话。

    同一轮里每一步都必须固定同一条路由（对齐 dsh-acp 的路由快照绑定），
    所以重复的相同选择不重复记：只留第一次（turn 的首步）与最后一次。
    """
    last_used: dict[str, Any] | None = None
    pending: dict[str, Any] | None = None
    for event in events:
        if event.get("type") != "model/selection":
            continue
        payload = event.get("payload") or {}
        # 完整的请求头（alias）与路由结果（provider/model）都留着：
        # 排查「为什么这轮换了模型」时两者缺一不可。
        selection = {
            "alias": payload.get("alias"),
            "provider": payload.get("provider"),
            "model": payload.get("model"),
            "deployment": payload.get("deployment"),
            "turn_id": event.get("turn_id"),
            "log_seq": event.get("log_seq"),
        }
        last_used = selection
        if payload.get("status") == "pending":
            pending = selection
        elif pending is not None and pending.get("alias") == selection.get("alias"):
            # 回包落定：同一个 alias 的 pending 清掉（对齐 DSH 的匹配清除）。
            pending = None
    return {"lastUsed": last_used, "pending": pending}


#: 派生投影名（`derived_state.name`）。
DERIVED_MESSAGES = "messages"

#: 进模型历史的事件类型。其余类型（流式增量、状态事件、inbox 事件）不进历史。
HISTORY_EVENT_TYPES = ("user/message", "assistant/message", "tool/call", "tool/result")

#: 核心事件类型白名单。日志里出现白名单之外、又没有 `ignorable: true` 的类型时，
#: 读取方拒绝整份日志（对齐 DSH：防止老代码写进新语义被新代码静默吞掉）。
CORE_EVENT_TYPES = frozenset(
    {
        "turn/start",
        "turn/end",
        # 挂起：轮次还开着，只是等人工确认（判据 9）。恢复后再补 turn/end。
        "turn/suspended",
        "step/start",
        "step/end",
        "user/message",
        "system/message",
        "assistant/message",
        "assistant/attempt",
        "tool/call",
        "tool/result",
        "request/header",
        "request/context",
        "session/end-seed",
        # Portico 扩展
        "agent/inbox/spliced",
        "agent/inbox/inserted",
        "agent/inbox/claimed",
        "agent/inbox/settled",
        "agent/inbox/released",
        "agent/inbox/discarded",
        "approval/asked",
        "approval/decided",
        # 提问通道：等答案的成对审计（与审批分开，各算各的）。
        "question/asked",
        "question/decided",
        "model/selection",
        "context/compacted",
        # 回溯一轮（重新生成 / 编辑重发）：payload.turn_id 指向被作废的轮次。
        "turn.rewound",
    }
)

#: 写者租约时长。够一轮生成跑完（含工具审批等待）即可；进程崩溃后过期可接管。
WRITER_LEASE = timedelta(minutes=30)


class SessionLogError(Exception):
    """日志层的错误基类。"""


class WriterConflict(SessionLogError):
    """另一个写者持有本会话的写租约（判据 13）。"""

    def __init__(self, session_id: str, owner: str) -> None:
        super().__init__(f"会话 {session_id} 已被写者 {owner} 持有，拒绝并发写入")
        self.session_id = session_id
        self.owner = owner


class UnknownEventType(SessionLogError):
    """日志里出现未知类型且未标 `ignorable`：拒绝整份日志。"""

    def __init__(self, session_id: str, event_type: str, log_seq: int) -> None:
        super().__init__(
            f"会话 {session_id} 的日志里有未知事件类型 {event_type!r}（log_seq={log_seq}），"
            "且未标 ignorable=true；拒绝读取整份日志"
        )
        self.session_id = session_id
        self.event_type = event_type
        self.log_seq = log_seq


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.isoformat()


def _get(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> Any:  # noqa: ANN401
    return conn.execute(sql, params).fetchone()


class SessionLog:
    """`session_log_events` 的读写 + 派生 + 单写者租约。

    所有方法同步执行，调用点不得在事务中 await。连接由调用方注入，
    与 `SessionStore` 共用同一个连接（同一事务里可跨表操作）。
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        #: 本进程持有的写者标识；`lease()` 内非空。
        self._owner: str | None = None

    # ---------- 写者租约（判据 13） ----------

    def _owner_of(self, session_id: str) -> str | None:
        row = _get(
            self._conn,
            "SELECT owner, expires_at FROM session_writers WHERE session_id = ?",
            (session_id,),
        )
        if row is None:
            return None
        expires = row["expires_at"]
        try:
            deadline = datetime.fromisoformat(expires)
        except (TypeError, ValueError):
            return None
        if deadline <= _utcnow():
            # 过期：视为无人持有（崩溃接管）。
            return None
        return str(row["owner"])

    @contextmanager
    def lease(self, session_id: str, owner: str | None = None) -> Iterator[str]:
        """取得会话写租约；已被别人持有则抛 `WriterConflict`。

        退出时释放；异常路径同样释放，避免把会话锁死。
        """
        ident = owner or f"{uuid.uuid4().hex[:12]}"
        previous = self._owner
        if previous == ident:
            # 同 owner 重入：外层已经持着租约，内层退出时**不许**释放，
            # 否则外层剩下的写入会变成无租约写入（判据 13 被绕过）。
            yield ident
            return
        self._acquire(session_id, ident)
        self._owner = ident
        try:
            yield ident
        finally:
            self._owner = previous
            self._release(session_id, ident)

    def _acquire(self, session_id: str, ident: str) -> None:
        now = _utcnow()
        with self._conn:
            holder = self._owner_of(session_id)
            if holder is not None and holder != ident:
                raise WriterConflict(session_id, holder)
            self._conn.execute(
                "INSERT INTO session_writers (session_id, owner, acquired_at, expires_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(session_id) DO UPDATE SET"
                "  owner = excluded.owner,"
                "  acquired_at = excluded.acquired_at,"
                "  expires_at = excluded.expires_at",
                (session_id, ident, _iso(now), _iso(now + WRITER_LEASE)),
            )

    def _release(self, session_id: str, ident: str) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM session_writers WHERE session_id = ? AND owner = ?",
                (session_id, ident),
            )

    def force_release(self, session_id: str) -> None:
        """无条件释放租约（进程停机时用，不校验 owner）。

        正常路径由 `lease()` 的 finally 释放；但停机时后台任务可能已经被取消、
        或卡在不可取消的等待里，租约行会一直留到过期（线上 2026-12-24 的会话
        就留下了一条 17:02:55 过期的写者，恢复卡也因此一直挂着）。
        """
        with self._conn:
            self._conn.execute("DELETE FROM session_writers WHERE session_id = ?", (session_id,))

    @property
    def current_owner(self) -> str | None:
        """本对象当前持有的写者标识（没有则为 None）。

        供 store 在整轮租约期间逐条落库时复用同一把租约——每次写入另取一把
        随机租约，会和外层整轮租约自撞（判据 13 会把自己的写入拒掉）。
        """
        return self._owner

    def current_writer(self, session_id: str) -> str | None:
        """当前持租约者（过期返回 None）；给测试与诊断用。"""
        return self._owner_of(session_id)

    # ---------- 追加 ----------

    def next_seq(self, session_id: str) -> int:
        row = _get(
            self._conn,
            "SELECT COALESCE(MAX(log_seq), 0) AS last FROM session_log_events WHERE session_id = ?",
            (session_id,),
        )
        return int(row["last"] if row is not None else 0) + 1

    def append(
        self,
        *,
        session_id: str,
        turn_id: str,
        type: str,
        payload: dict[str, Any] | None = None,
        rpc_id: str | None = None,
        require_lease: bool = True,
    ) -> dict[str, Any]:
        """追加一条事件，返回事件行。

        `require_lease=False` 只给迁移脚本与派生重建用（它们由单线程控制）。
        """
        if require_lease and self._owner is None:
            raise SessionLogError(
                f"追加事件前必须持有写者租约（会话 {session_id}）；请用 with log.lease(...)"
            )
        ident = f"log_{uuid.uuid4().hex}"
        now = _iso(_utcnow())
        with self._conn:
            seq = self.next_seq(session_id)
            self._conn.execute(
                "INSERT INTO session_log_events"
                " (id, session_id, log_seq, turn_id, type, payload_json, rpc_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    ident,
                    session_id,
                    seq,
                    turn_id,
                    type,
                    json.dumps(payload or {}, ensure_ascii=False, default=str),
                    rpc_id,
                    now,
                ),
            )
        return {
            "id": ident,
            "session_id": session_id,
            "log_seq": seq,
            "turn_id": turn_id,
            "type": type,
            "payload": payload or {},
            "rpc_id": rpc_id,
            "created_at": now,
        }

    # ---------- 读取 ----------

    def events(self, session_id: str, *, types: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        """会话全部事件，按 log_seq 升序；可按类型过滤。

        读取时校验未知类型：出现白名单外且未标 `ignorable` 的类型就抛
        `UnknownEventType`（拒绝整份日志），并带上出错事件的 log_seq。
        """
        sql = "SELECT * FROM session_log_events WHERE session_id = ?"
        params: list[Any] = [session_id]
        if types:
            placeholders = ",".join("?" for _ in types)
            sql += f" AND type IN ({placeholders})"
            params.extend(types)
        sql += " ORDER BY log_seq ASC"
        rows = self._conn.execute(sql, params).fetchall()
        events = [self._row_to_event(row) for row in rows]
        if types is None:
            self._check_types(session_id, events)
        return events

    def _row_to_event(self, row: sqlite3.Row) -> dict[str, Any]:
        payload = json.loads(row["payload_json"] or "{}")
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "log_seq": int(row["log_seq"]),
            "turn_id": row["turn_id"],
            "type": row["type"],
            "payload": payload,
            "rpc_id": row["rpc_id"] if "rpc_id" in row.keys() else None,
            "created_at": row["created_at"],
        }

    @staticmethod
    def _check_types(session_id: str, events: list[dict[str, Any]]) -> None:
        for event in events:
            etype = event["type"]
            if etype in CORE_EVENT_TYPES:
                continue
            if (event["payload"] or {}).get("ignorable") is True:
                continue
            raise UnknownEventType(session_id, etype, event["log_seq"])

    def tail(self, session_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """最近 limit 条事件（升序），给崩溃修复找开放尾部用。"""
        rows = self._conn.execute(
            "SELECT * FROM session_log_events WHERE session_id = ?"
            " ORDER BY log_seq DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        return [self._row_to_event(row) for row in reversed(rows)]

    # ---------- rpcId 幂等 ----------

    def find_by_rpc(self, session_id: str, rpc_id: str) -> dict[str, Any] | None:
        row = _get(
            self._conn,
            "SELECT * FROM session_log_events WHERE session_id = ? AND rpc_id = ? LIMIT 1",
            (session_id, rpc_id),
        )
        return None if row is None else self._row_to_event(row)

    def submitted(self, session_id: str, rpc_id: str) -> dict[str, Any] | None:
        """该 rpcId 是否已提交过；返回原接受结果（没有返回 None）。"""
        row = _get(
            self._conn,
            "SELECT response_json FROM submitted_requests WHERE session_id = ? AND rpc_id = ?",
            (session_id, rpc_id),
        )
        if row is None:
            return None
        try:
            return json.loads(row["response_json"] or "{}")
        except (TypeError, ValueError):
            return {}

    def record_submitted(
        self, *, session_id: str, rpc_id: str, turn_id: str, response: dict[str, Any]
    ) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO submitted_requests"
                " (session_id, rpc_id, turn_id, response_json, created_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id, rpc_id) DO NOTHING",
                (
                    session_id,
                    rpc_id,
                    turn_id,
                    json.dumps(response, ensure_ascii=False, default=str),
                    _iso(_utcnow()),
                ),
            )

    # ---------- 派生：版本戳 ----------

    def derived_version(self, session_id: str, name: str = DERIVED_MESSAGES) -> str | None:
        row = _get(
            self._conn,
            "SELECT version FROM derived_state WHERE session_id = ? AND name = ?",
            (session_id, name),
        )
        return None if row is None else str(row["version"])

    def mark_derived(
        self, *, session_id: str, name: str, version: str, row_count: int
    ) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO derived_state (session_id, name, version, built_at, row_count)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id, name) DO UPDATE SET"
                "  version = excluded.version,"
                "  built_at = excluded.built_at,"
                "  row_count = excluded.row_count",
                (session_id, name, version, _iso(_utcnow()), row_count),
            )

    def needs_rebuild(self, session_id: str, name: str = DERIVED_MESSAGES) -> bool:
        """派生投影版本不符或缺失（判据 12）。"""
        return self.derived_version(session_id, name) != DERIVE_VERSION


# ---------- 派生器 ----------


def derive_messages(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从日志事件派生模型历史条目（按 log_seq 升序）。

    这是**唯一**的历史来源（规格 §2.1）：`messages` 表由它物化，读取方不再自己
    拼历史。派生是纯函数——同样的输入永远得到同样的输出，便于字节级比对。

    派生规则：
    * `user/message` / `assistant/message` → `item_type=message` 的条目；
    * `tool/call` → `function_call`；`tool/result` → `function_call_output`；
    * 其余事件类型（turn/start、assistant/attempt、inbox…）**不进**历史。

    派生失败**只跳行**：单条事件载荷坏了就记日志并跳过，绝不抛异常
    （判据 12：派生抛异常不许让追加失败）。跳过的行会在返回值的
    `skipped` 里留痕——这里用第二个返回值表达，调用方可以记日志。
    """
    return _derive(events)[0]


def _derive(events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    # 先扫一遍拿到被回溯的轮次：派生是「以事件为准」的，回溯事件出现之前
    # 写的旧轮事件仍然留在日志里（审计要保留），但不能再进模型历史。
    rewound_turns = _rewound_turn_ids(events)
    messages: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for event in events:
        etype = event.get("type")
        if etype not in HISTORY_EVENT_TYPES:
            continue
        if event.get("turn_id") in rewound_turns:
            # 被回溯轮次的 user / assistant / tool 事件全部跳过。
            continue
        try:
            messages.append(_event_to_message(event))
        except Exception as exc:  # noqa: BLE001 - 派生失败只跳行，绝不让追加失败
            LOGGER.warning(
                "派生历史时跳过坏事件 %s（log_seq=%s）：%s",
                event.get("id"),
                event.get("log_seq"),
                exc,
            )
            skipped.append({"event_id": event.get("id"), "reason": str(exc)})
    return messages, skipped


def _rewound_turn_ids(events: list[dict[str, Any]]) -> set[str]:
    """日志里所有 `turn.rewound` 指向的轮次 id。

    这类事件本身落在合成轮次 `state` 上，被回溯的轮次写在 payload 里；
    载荷缺 `turn_id` 的回溯事件直接忽略（派生只跳行，不因坏数据失败）。
    """
    rewound: set[str] = set()
    for event in events:
        if event.get("type") != "turn.rewound":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        turn_id = payload.get("turn_id")
        if isinstance(turn_id, str) and turn_id:
            rewound.add(turn_id)
    return rewound


def _event_to_message(event: dict[str, Any]) -> dict[str, Any]:
    payload = event.get("payload")
    if not isinstance(payload, dict):
        raise ValueError(f"载荷不是对象：{type(payload).__name__}")
    etype = event["type"]
    created_at = str(event.get("created_at") or "")
    turn_id = event.get("turn_id")
    seq = int(event.get("log_seq") or 0)

    if etype == "tool/call":
        call_id = payload.get("call_id")
        if not call_id:
            raise ValueError("tool/call 缺 call_id")
        # 以载荷里的原始 meta 为准：增量物化与全量重建必须产出同一份 meta，
        # 不能因为派生路径「顺手补了个 null」就产生差异（否则往返不一致）。
        meta = dict(payload["meta"]) if isinstance(payload.get("meta"), dict) else {}
        meta.setdefault("call_id", call_id)
        if payload.get("name") is not None:
            meta.setdefault("name", payload["name"])
        if payload.get("arguments") is not None:
            meta.setdefault("arguments", payload["arguments"])
        return {
            "id": payload.get("item_id") or f"item_{seq}",
            "session_id": event.get("session_id"),
            "parent_id": payload.get("parent_id"),
            "role": "assistant",
            "content": [],
            "usage": None,
            "status": payload.get("status") or "completed",
            "created_at": created_at,
            "item_type": "function_call",
            "meta": meta,
            "turn_id": turn_id,
            "seq": seq,
        }

    if etype == "tool/result":
        call_id = payload.get("call_id")
        if not call_id:
            raise ValueError("tool/result 缺 call_id")
        meta = dict(payload["meta"]) if isinstance(payload.get("meta"), dict) else {}
        meta.setdefault("call_id", call_id)
        if payload.get("name") is not None:
            meta.setdefault("name", payload["name"])
        if payload.get("arguments") is not None:
            meta.setdefault("arguments", payload["arguments"])
        if payload.get("vendor") is not None:
            meta.setdefault("vendor", payload["vendor"])
        output = payload.get("output")
        content = payload.get("content")
        if content is None:
            content = [{"type": "text", "text": "" if output is None else str(output)}]
        return {
            "id": payload.get("item_id") or f"item_{seq}",
            "session_id": event.get("session_id"),
            "parent_id": payload.get("parent_id"),
            "role": "tool",
            "content": content,
            "usage": None,
            "status": payload.get("status") or "completed",
            "created_at": created_at,
            "item_type": "function_call_output",
            "meta": meta,
            "turn_id": turn_id,
            "seq": seq,
        }

    # user/message、assistant/message
    role = payload.get("role")
    if role not in ("user", "assistant", "system"):
        # 兜底：按事件类型推断，而不是直接信任载荷。
        role = "user" if etype == "user/message" else "assistant"
    content = payload.get("content")
    if content is None:
        content = []
    if not isinstance(content, list):
        raise ValueError(f"content 不是数组：{type(content).__name__}")
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    return {
        "id": payload.get("item_id") or f"item_{seq}",
        "session_id": event.get("session_id"),
        "parent_id": payload.get("parent_id"),
        "role": role,
        "content": content,
        "usage": payload.get("usage"),
        "status": payload.get("status") or "completed",
        "created_at": created_at,
        "item_type": "message",
        "meta": meta,
        "turn_id": turn_id,
        "seq": seq,
    }

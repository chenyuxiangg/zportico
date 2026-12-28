"""会话收件箱：事件 + 投影（对齐 DSH 的 `agent/inbox/*`）。

为什么不再是可删表
------------------
`session_inbox` 时代，领取就是 `SELECT` + `DELETE`：进程在「领取」与「这一轮真的
把它发出去」之间崩掉，消息永久消失；也没有任何地方记录「谁领走了它、后来落定还是
放回」。线上暴露的插话缺陷（next_step 永不派发、跨轮复活、领取即删行）都是这个形状。

现在每次变更只追加事件（`session_events` 里 `agent/inbox/*`），队列与「已领取未落定」
都由事件**折叠**出来，写进 `inbox_projection` 这张可重建的投影表：

- **领取**（claimed）：条目从队列移到「已领取」，**不删行**——崩溃后仍可恢复；
- **落定**（settled）：这一步真的开始了，条目进入历史，领取结束；
- **放回**（released）：轮次在 step 开始前结束，整批按领取顺序回到 next-turn 队首；
- **丢弃**（discarded）：用户删掉，或停止时选择清空队列。

折叠是纯函数并且**严格校验**：splice 坐标越界、跨队列重复标识、落定/放回一条没被
领取的条目，都会抛 `InboxProjectionError` 并带上出错事件的 seq——宁可响亮失败，
也不静默丢一条用户消息。

与 DSH 的两处有意差异（Portico 侧的形状约束）：

1. DSH 在轮次边界「原子领取全部 next-step + 一条 next-turn」；Portico 的轮次边界
   目前只有后台 runner 领一条 next-turn，next-step 在步骤边界与轮次收尾时领取。
   轮次边界领取全部 next-step 留给 turn 持久状态机那一阶段。
2. DSH 在 `step/start` 提交时才把领取的输入写进历史；Portico 的用户消息在
   `_prepare_turn` 里就落库了，所以「放回」的判据是「用户消息落库前失败」。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from portico_api_v1_store import SessionStore, new_id, utcnow_iso

LOGGER = logging.getLogger("portico.api_v1.inbox")

#: 两个待处理列表（DSH 的 next-turn / next-step）。
TARGETS = ("next_turn", "next_step")

EVENT_SPLICED = "agent/inbox/spliced"
EVENT_CLAIMED = "agent/inbox/claimed"
EVENT_SETTLED = "agent/inbox/settled"
EVENT_RELEASED = "agent/inbox/released"
EVENT_DISCARDED = "agent/inbox/discarded"
EVENT_PROMOTED = "agent/inbox/promoted"

#: 折叠时只认这些类型；出现别的 `agent/inbox/*` 一律报错（对齐 DSH「未知事件拒绝整份日志」）。
KNOWN_EVENTS = (
    EVENT_SPLICED,
    EVENT_CLAIMED,
    EVENT_SETTLED,
    EVENT_RELEASED,
    EVENT_DISCARDED,
    EVENT_PROMOTED,
)


class InboxProjectionError(RuntimeError):
    """折叠收件箱事件时发现历史不自洽（越界坐标 / 重复标识 / 未知条目）。"""

    def __init__(self, seq: int, reason: str) -> None:
        super().__init__(f"收件箱事件 seq={seq} 无法折叠：{reason}")
        self.seq = seq
        self.reason = reason


@dataclass
class Entry:
    """队列里的一条消息（或已领取未落定的一条）。"""

    id: str
    target: str
    text: str
    items: list[dict[str, Any]] | None = None
    created_at: str = ""
    enqueue_seq: int = 0
    state: str = "queued"
    claim_id: str | None = None
    claimed_turn_id: str | None = None

    def as_dict(self, session_id: str, position: int) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": session_id,
            "target": self.target,
            "text": self.text,
            "seq": self.enqueue_seq,
            "position": position,
            "created_at": self.created_at,
            "items": self.items,
            "state": self.state,
            "claim_id": self.claim_id,
        }


@dataclass
class InboxState:
    """折叠结果：两个队列 + 已领取未落定。"""

    queues: dict[str, list[Entry]] = field(default_factory=lambda: {t: [] for t in TARGETS})
    claimed: dict[str, Entry] = field(default_factory=dict)

    def find_queued(self, item_id: str) -> Entry | None:
        for target in TARGETS:
            for entry in self.queues[target]:
                if entry.id == item_id:
                    return entry
        return None

    def exists(self, item_id: str) -> bool:
        return item_id in self.claimed or self.find_queued(item_id) is not None


@dataclass
class Claim:
    """一次领取：同批条目共用一个 claim_id，落定/放回都按它成批处理。"""

    claim_id: str
    turn_id: str | None
    entries: list[Entry]


# ---------- 折叠（纯函数） ----------


def _require(payload: dict[str, Any], key: str, seq: int) -> Any:
    value = payload.get(key)
    if value in (None, ""):
        raise InboxProjectionError(seq, f"事件缺字段 {key}")
    return value


def _index(payload: dict[str, Any], key: str, seq: int, *, upper: int) -> int:
    value = payload.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise InboxProjectionError(seq, f"{key} 必须是整数：{value!r}")
    if value < 0 or value > upper:
        raise InboxProjectionError(seq, f"{key} 越界：{value}（上限 {upper}）")
    return value


def _apply_spliced(state: InboxState, payload: dict[str, Any], seq: int, counter: int) -> int:
    target = payload.get("target")
    if target not in TARGETS:
        raise InboxProjectionError(seq, f"未知的队列：{target!r}")
    queue = state.queues[target]
    start = _index(payload, "start", seq, upper=len(queue))
    removed = payload.get("removed_count") or 0
    if not isinstance(removed, int) or isinstance(removed, bool) or removed < 0:
        raise InboxProjectionError(seq, f"removed_count 必须是非负整数：{removed!r}")
    if start + removed > len(queue):
        raise InboxProjectionError(seq, f"removed_count 越界：{removed}（起点 {start}，队列长度 {len(queue)}）")
    del queue[start : start + removed]
    inserted = payload.get("inserted") or []
    if not isinstance(inserted, list):
        raise InboxProjectionError(seq, "inserted 必须是列表")
    seen: set[str] = set()
    for offset, raw in enumerate(inserted):
        if not isinstance(raw, dict):
            raise InboxProjectionError(seq, "inserted 条目必须是对象")
        ident = str(raw.get("id") or "")
        if not ident:
            raise InboxProjectionError(seq, "inserted 条目缺 id")
        if ident in seen or state.exists(ident):
            # DSH：MessageId 在两个待处理列表之间唯一，重复即历史损坏。
            raise InboxProjectionError(seq, f"标识重复：{ident}")
        seen.add(ident)
        counter += 1
        queue.insert(
            start + offset,
            Entry(
                id=ident,
                target=target,
                text=str(raw.get("text") or ""),
                items=raw.get("items") or None,
                created_at=str(raw.get("created_at") or ""),
                enqueue_seq=counter,
            ),
        )
    return counter


def _apply_claimed(state: InboxState, payload: dict[str, Any], seq: int) -> None:
    ident = str(_require(payload, "id", seq))
    claim_id = str(_require(payload, "claim_id", seq))
    entry = state.find_queued(ident)
    if entry is None:
        raise InboxProjectionError(seq, f"领取了不在队列里的条目：{ident}")
    state.queues[entry.target].remove(entry)
    entry.state = "claimed"
    entry.claim_id = claim_id
    entry.claimed_turn_id = payload.get("turn_id")
    state.claimed[ident] = entry


def _apply_settled(state: InboxState, payload: dict[str, Any], seq: int) -> None:
    ident = str(_require(payload, "id", seq))
    entry = state.claimed.get(ident)
    if entry is None:
        raise InboxProjectionError(seq, f"落定了未领取的条目：{ident}")
    if entry.claim_id != payload.get("claim_id"):
        raise InboxProjectionError(seq, f"落定的 claim_id 与领取不一致：{ident}")
    del state.claimed[ident]


def _apply_released(state: InboxState, payload: dict[str, Any], seq: int) -> None:
    ident = str(_require(payload, "id", seq))
    entry = state.claimed.get(ident)
    if entry is None:
        raise InboxProjectionError(seq, f"放回了未领取的条目：{ident}")
    if entry.claim_id != payload.get("claim_id"):
        raise InboxProjectionError(seq, f"放回的 claim_id 与领取不一致：{ident}")
    target = payload.get("target") or "next_turn"
    if target not in TARGETS:
        raise InboxProjectionError(seq, f"未知的队列：{target!r}")
    queue = state.queues[target]
    start = _index(payload, "start", seq, upper=len(queue))
    del state.claimed[ident]
    entry.state = "queued"
    entry.claim_id = None
    entry.claimed_turn_id = None
    entry.target = target
    queue.insert(start, entry)


def _apply_discarded(state: InboxState, payload: dict[str, Any], seq: int) -> None:
    ident = str(_require(payload, "id", seq))
    entry = state.find_queued(ident)
    if entry is None:
        if ident in state.claimed:
            raise InboxProjectionError(seq, f"丢弃了已领取未落定的条目：{ident}")
        raise InboxProjectionError(seq, f"丢弃了不在队列里的条目：{ident}")
    state.queues[entry.target].remove(entry)


def _apply_promoted(state: InboxState, payload: dict[str, Any], seq: int) -> None:
    ident = str(_require(payload, "id", seq))
    entry = state.find_queued(ident)
    if entry is None:
        raise InboxProjectionError(seq, f"提升了不在队列里的条目：{ident}")
    if entry.target != "next_turn":
        raise InboxProjectionError(seq, f"只有 next_turn 的条目能提升为插话：{ident}")
    state.queues["next_turn"].remove(entry)
    entry.target = "next_step"
    state.queues["next_step"].append(entry)


def fold_inbox_events(events: list[dict[str, Any]]) -> InboxState:
    """把一个会话的收件箱事件折叠成队列 + 已领取；不自洽就抛错并指出出错 seq。"""
    state = InboxState()
    counter = 0
    for event in events:
        seq = int(event.get("stream_seq") or 0)
        etype = str(event.get("type") or "")
        payload = event.get("payload")
        if not isinstance(payload, dict):
            raise InboxProjectionError(seq, "事件载荷必须是对象")
        if etype == EVENT_SPLICED:
            counter = _apply_spliced(state, payload, seq, counter)
        elif etype == EVENT_CLAIMED:
            _apply_claimed(state, payload, seq)
        elif etype == EVENT_SETTLED:
            _apply_settled(state, payload, seq)
        elif etype == EVENT_RELEASED:
            _apply_released(state, payload, seq)
        elif etype == EVENT_DISCARDED:
            _apply_discarded(state, payload, seq)
        elif etype == EVENT_PROMOTED:
            _apply_promoted(state, payload, seq)
        else:
            raise InboxProjectionError(seq, f"未知的收件箱事件类型：{etype}")
    return state


# ---------- 事件 + 投影 ----------


class SessionInbox:
    """收件箱读写：每次变更追加事件，再把折叠结果写回投影表。"""

    def __init__(self, store: SessionStore) -> None:
        self._store = store

    # ---- 读 ----

    def state(self, session_id: str) -> InboxState:
        """按事件折叠出当前状态（顺带校验历史）。"""
        return fold_inbox_events(self._store.inbox_events(session_id))

    def list(self, session_id: str) -> list[dict[str, Any]]:
        """队列（next_turn 在前、next_step 在后）+ 已领取未落定，供界面展示。"""
        state = self.state(session_id)
        items: list[dict[str, Any]] = []
        for target in TARGETS:
            for position, entry in enumerate(state.queues[target]):
                items.append(entry.as_dict(session_id, position))
        for entry in state.claimed.values():
            items.append(entry.as_dict(session_id, -1))
        return items

    def get(self, session_id: str, item_id: str) -> dict[str, Any] | None:
        for item in self.list(session_id):
            if item["id"] == item_id:
                return item
        return None

    def claimed_entries(self, session_id: str) -> list[Entry]:
        return list(self.state(session_id).claimed.values())

    def queued_sessions(self) -> list[str]:
        """还有排队条目的会话（启动时据投影重新 kick，避免崩溃后队列停摆）。"""

        with self._store.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT session_id FROM inbox_projection WHERE state = 'queued'"
            ).fetchall()
        return [str(row["session_id"]) for row in rows]

    # ---- 写 ----

    def _append(self, session_id: str, etype: str, payload: dict[str, Any]) -> None:
        self._store.append_state_event(session_id=session_id, type=etype, payload=payload)

    def _sync(self, session_id: str) -> InboxState:
        """折叠事件并覆盖投影表；投影永远等于折叠结果。"""
        state = self.state(session_id)
        self._write_projection(session_id, state)
        return state

    def _write_projection(self, session_id: str, state: InboxState) -> None:
        now = utcnow_iso()
        rows: list[tuple[Any, ...]] = []
        for target in TARGETS:
            for position, entry in enumerate(state.queues[target]):
                rows.append(
                    (
                        session_id,
                        entry.id,
                        target,
                        position,
                        entry.enqueue_seq,
                        entry.text,
                        json.dumps(entry.items, ensure_ascii=False) if entry.items else None,
                        "queued",
                        None,
                        None,
                        entry.created_at,
                        now,
                    )
                )
        for entry in state.claimed.values():
            rows.append(
                (
                    session_id,
                    entry.id,
                    entry.target,
                    -1,
                    entry.enqueue_seq,
                    entry.text,
                    json.dumps(entry.items, ensure_ascii=False) if entry.items else None,
                    "claimed",
                    entry.claim_id,
                    entry.claimed_turn_id,
                    entry.created_at,
                    now,
                )
            )
        with self._store.connection() as conn:
            conn.execute("DELETE FROM inbox_projection WHERE session_id = ?", (session_id,))
            conn.executemany(
                "INSERT INTO inbox_projection"
                " (session_id, id, target, position, enqueue_seq, text, items_json,"
                "  state, claim_id, claimed_turn_id, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

    def rebuild(self, session_id: str) -> InboxState:
        """按事件重建投影；历史不自洽时抛 `InboxProjectionError`（带出错 seq）。"""
        return self._sync(session_id)

    def enqueue(
        self,
        session_id: str,
        *,
        target: str,
        text: str,
        items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if target not in TARGETS:
            raise ValueError(f"未知的收件箱类别：{target}")
        state = self.state(session_id)
        entry = {
            "id": new_id("inbox"),
            "target": target,
            "text": text,
            "items": items or None,
            "created_at": utcnow_iso(),
        }
        self._append(
            session_id,
            EVENT_SPLICED,
            {
                "target": target,
                "start": len(state.queues[target]),
                "removed_count": 0,
                "inserted": [entry],
            },
        )
        self._sync(session_id)
        return self.get(session_id, entry["id"]) or entry  # type: ignore[return-value]

    def claim(
        self,
        session_id: str,
        *,
        target: str,
        turn_id: str | None = None,
        limit: int | None = None,
    ) -> Claim | None:
        """领取队首的条目（默认一条）；**不删行**，只追加 claimed 事件。"""
        state = self.state(session_id)
        queue = state.queues[target]
        entries = queue[: limit if limit is not None else len(queue)]
        if not entries:
            return None
        claim_id = new_id("claim")
        for entry in entries:
            self._append(
                session_id,
                EVENT_CLAIMED,
                {"id": entry.id, "claim_id": claim_id, "turn_id": turn_id, "target": target},
            )
        claimed = self._sync(session_id).claimed
        return Claim(claim_id=claim_id, turn_id=turn_id, entries=[claimed[e.id] for e in entries])

    def _claimed_for(self, session_id: str, claim_id: str) -> list[Entry]:
        return [entry for entry in self.state(session_id).claimed.values() if entry.claim_id == claim_id]

    def settle(
        self, session_id: str, claim_id: str, *, reason: str = "", turn_id: str | None = None
    ) -> int:
        """落定一次领取：这一步真的开始了，条目不再回到队列。幂等（重复调用返回 0）。"""
        entries = self._claimed_for(session_id, claim_id)
        if not entries:
            return 0
        for entry in entries:
            self._append(
                session_id,
                EVENT_SETTLED,
                {"id": entry.id, "claim_id": claim_id, "reason": reason, "turn_id": turn_id},
            )
        self._sync(session_id)
        return len(entries)

    def settle_all_claimed(self, session_id: str, *, reason: str = "") -> int:
        """把当前所有「已领取未落定」的条目落定（用户停止并丢弃队列时用）。

        DSH：清空队列的取消会**落定**领取，而不是放回——用户已经明确表示这些输入
        不要了。落定之后，持有这次领取的轮次再调 `release()` 是幂等空转，不会把
        已经丢掉的条目变回排队。
        """
        settled = 0
        for claim_id in {entry.claim_id for entry in self.claimed_entries(session_id) if entry.claim_id}:
            settled += self.settle(session_id, str(claim_id), reason=reason)
        return settled

    def release(self, session_id: str, claim_id: str, *, reason: str = "") -> int:
        """放回一次领取：整批按领取顺序回到 next-turn 队首。幂等。"""
        entries = self._claimed_for(session_id, claim_id)
        if not entries:
            return 0
        for index, entry in enumerate(entries):
            self._append(
                session_id,
                EVENT_RELEASED,
                {
                    "id": entry.id,
                    "claim_id": claim_id,
                    "reason": reason,
                    "target": "next_turn",
                    "start": index,
                },
            )
        self._sync(session_id)
        return len(entries)

    def discard(self, session_id: str, item_id: str, *, outcome: str = "canceled") -> bool:
        """丢弃一条**还在排队**的条目；已领取未落定的条目不能丢（调用方先判 409）。"""
        state = self.state(session_id)
        entry = state.find_queued(item_id)
        if entry is None:
            return False
        self._append(session_id, EVENT_DISCARDED, {"id": item_id, "outcome": outcome})
        self._sync(session_id)
        return True

    def discard_all(self, session_id: str, *, outcome: str = "canceled") -> int:
        """清空还在排队的条目（停止时选择丢弃队列）。已领取的条目不动。"""
        state = self.state(session_id)
        queued = [entry for target in TARGETS for entry in state.queues[target]]
        for entry in queued:
            self._append(session_id, EVENT_DISCARDED, {"id": entry.id, "outcome": outcome})
        if queued:
            self._sync(session_id)
        return len(queued)

    def promote(self, session_id: str, item_id: str) -> dict[str, Any] | None:
        """把一条排队的 next_turn 提升为插话（next_step）。"""
        state = self.state(session_id)
        entry = state.find_queued(item_id)
        if entry is None or entry.target != "next_turn":
            return None
        self._append(session_id, EVENT_PROMOTED, {"id": item_id})
        self._sync(session_id)
        return self.get(session_id, item_id)

    def recover_claimed(self, session_id: str) -> int:
        """进程重启后把「已领取未落定」的条目放回 next-turn 队首（领取它们的轮次已不存在）。"""
        released = 0
        for claim_id in {entry.claim_id for entry in self.claimed_entries(session_id) if entry.claim_id}:
            released += self.release(session_id, str(claim_id), reason="recovered")
        return released

    # ---- 旧表迁移 ----

    def migrate_legacy_table(self) -> int:
        """把 `session_inbox` 里的存量行转成 `agent/inbox/spliced` 事件，然后清空旧表。

        旧表保留（不再被任何代码读写）：这样回滚到上一版时老代码不会因为缺表而 500。
        真正 DROP 留到新队列稳定上线之后。
        """
        rows = self._store.legacy_inbox_rows()
        if not rows:
            return 0
        by_session: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_session.setdefault(str(row["session_id"]), []).append(row)
        migrated = 0
        for session_id, entries in by_session.items():
            state = self.state(session_id)
            # 已领取未落定的旧行（claimed_at 非空）：按规格放回 next-turn 队首，不静默丢。
            claimed = [row for row in entries if row.get("claimed_at")]
            queued = [row for row in entries if not row.get("claimed_at")]
            for row in queued:
                target = str(row["target"])
                if target not in TARGETS:
                    LOGGER.warning("旧收件箱行类别未知，按 next_turn 处理：%s", row["id"])
                    target = "next_turn"
                self._append(
                    session_id,
                    EVENT_SPLICED,
                    {
                        "target": target,
                        "start": len(state.queues[target]),
                        "removed_count": 0,
                        "inserted": [_legacy_entry(row, target)],
                    },
                )
                state = self.state(session_id)
                migrated += 1
            for index, row in enumerate(claimed):
                self._append(
                    session_id,
                    EVENT_SPLICED,
                    {
                        "target": "next_turn",
                        "start": index,
                        "removed_count": 0,
                        "inserted": [_legacy_entry(row, "next_turn")],
                    },
                )
                state = self.state(session_id)
                migrated += 1
            self._sync(session_id)
        self._store.clear_legacy_inbox()
        return migrated


def _legacy_entry(row: dict[str, Any], target: str) -> dict[str, Any]:
    raw = row.get("items_json")
    items = None
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        items = parsed if isinstance(parsed, list) else None
    return {
        "id": str(row["id"]),
        "target": target,
        "text": str(row["text"]),
        "items": items,
        "created_at": str(row.get("created_at") or ""),
    }

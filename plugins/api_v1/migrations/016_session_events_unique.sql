-- 002 的唯一索引漏了 session_id：所有会话的状态事件都用合成轮次 `state`，
-- 且轮内序号取负的 stream_seq。两个会话的事件数相同时，第二个会话的
-- `(state, seq)` 会撞上第一个会话，审批/停止/回溯这类状态事件直接 500。
-- 唯一性必须是「会话内的轮次序号」，不是全局的 `(turn_id, seq)`。
DROP INDEX IF EXISTS idx_session_events_turn_seq;

CREATE UNIQUE INDEX IF NOT EXISTS idx_session_events_turn_seq
    ON session_events (session_id, turn_id, seq);

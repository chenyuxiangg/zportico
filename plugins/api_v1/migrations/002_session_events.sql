-- api.v1：会话事件流（只追加，可回放）
--
-- 一次生成（turn）里的每个语义事件落一行；seq 与 SSE 帧 id 对齐（同一轮内从 1 递增）。
-- seq = 0 的那行是 turn.context，记的是这一轮的上下文（消息 id、别名等）。
CREATE TABLE IF NOT EXISTS session_events (
    id           TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id      TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    type         TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_session_events_turn_seq
    ON session_events(turn_id, seq);

CREATE INDEX IF NOT EXISTS idx_session_events_session
    ON session_events(session_id, created_at, id);

-- 会话收件箱（对齐 DSH 的 agent inbox）：正在生成时收到的消息先落库排队，
-- 不再直接 409；next_step 的条目会在下一次 step 边界插进当前轮（steer）。
CREATE TABLE IF NOT EXISTS session_inbox (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    target TEXT NOT NULL,              -- next_turn | next_step
    text TEXT NOT NULL,
    seq INTEGER NOT NULL,              -- 会话内自增，保证先来先发
    created_at TEXT NOT NULL,
    claimed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_session_inbox_session
    ON session_inbox (session_id, target, seq);

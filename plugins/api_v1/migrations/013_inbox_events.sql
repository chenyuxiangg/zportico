-- 收件箱事件化（对齐 DSH 的 agent/inbox/*）。
--
-- 以前队列是「可删表」：claim_inbox / claim_all 读出来就 DELETE，进程在领取与
-- 派发之间崩掉，这条消息就永久消失；也没有任何地方记录「谁在什么时候领走了它、
-- 后来落定还是放回」。现在状态由 session_events 里的 agent/inbox/* 事件派生，
-- 本表只是**可重建的投影**：任何时候都能用事件重放覆盖它。
--
-- 投影与事件不一致时以事件为准（见 portico_api_v1_inbox.SessionInbox.rebuild）。
CREATE TABLE IF NOT EXISTS inbox_projection (
    session_id     TEXT NOT NULL,
    id             TEXT NOT NULL,
    target         TEXT NOT NULL,          -- next_turn | next_step
    position       INTEGER NOT NULL,       -- 目标队列内的位置（0 = 队首）
    enqueue_seq    INTEGER NOT NULL,       -- 入队序号（事件重放时重新编号）
    text           TEXT NOT NULL,
    items_json     TEXT,                   -- 完整规范条目（带附件时才有）
    state          TEXT NOT NULL,          -- queued | claimed
    claim_id       TEXT,
    claimed_turn_id TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (session_id, id)
);

CREATE INDEX IF NOT EXISTS idx_inbox_projection_queue
    ON inbox_projection (session_id, target, state, position);

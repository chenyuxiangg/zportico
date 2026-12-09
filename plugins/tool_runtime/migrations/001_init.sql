-- tool.runtime：工具审批记录与会话级授权
--
-- 审批记录是「一个 turn 跨 HTTP 请求存活」的落点：挂起时写一条 pending，
-- 客户端确认后改状态，恢复请求再按状态决定执行还是回填拒绝。
CREATE TABLE IF NOT EXISTS tool_approvals (
    call_id        TEXT PRIMARY KEY,
    session_id     TEXT NOT NULL,
    request_id     TEXT NOT NULL DEFAULT '',
    name           TEXT NOT NULL,
    arguments_json TEXT NOT NULL DEFAULT '{}',
    status         TEXT NOT NULL DEFAULT 'pending',
    decision       TEXT,
    created_at     TEXT NOT NULL,
    decided_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_tool_approvals_session
    ON tool_approvals (session_id, status, created_at);

-- 「本会话始终允许」：批准一次后，同名工具在这个会话里不再问。
CREATE TABLE IF NOT EXISTS tool_grants (
    session_id TEXT NOT NULL,
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, name)
);

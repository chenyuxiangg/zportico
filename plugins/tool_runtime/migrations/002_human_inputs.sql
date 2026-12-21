-- tool.runtime：待用户回答的问题（提问通道）
--
-- 与 tool_approvals 分表存：审批问的是「要不要执行」，带「本会话始终允许」这种
-- 粘性授权；提问是一次性输入（选项或自由文本）。混在一张表里，「始终允许」和
-- 「这次就这么答」就分不清了。
--
-- 记录是「一个 turn 跨 HTTP 请求存活」的落点：挂起时写一条 pending，用户回答后
-- 改状态，恢复请求再按状态决定是回填答案还是回填拒绝。
CREATE TABLE IF NOT EXISTS human_inputs (
    input_id      TEXT PRIMARY KEY,
    call_id       TEXT NOT NULL,
    session_id    TEXT NOT NULL,
    request_id    TEXT NOT NULL DEFAULT '',
    name          TEXT NOT NULL,
    question      TEXT NOT NULL,
    options_json  TEXT NOT NULL DEFAULT '[]',
    status        TEXT NOT NULL DEFAULT 'pending',
    answer        TEXT,
    created_at    TEXT NOT NULL,
    decided_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_human_inputs_session
    ON human_inputs (session_id, status, created_at);

CREATE INDEX IF NOT EXISTS idx_human_inputs_call
    ON human_inputs (call_id);

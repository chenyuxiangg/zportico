-- ADE M6：合并前质量门的缓存（按会话 + worktree HEAD 记结果）
CREATE TABLE IF NOT EXISTS quality_gates (
    session_id TEXT NOT NULL,
    head_sha   TEXT NOT NULL,
    passed     INTEGER NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, head_sha)
);

-- 已定决策：拍板过的结论，压缩后仍随决策账本常驻。
-- 与 todo 分开存：todo 是「还要做什么」，decision 是「已经定了什么」。
CREATE TABLE IF NOT EXISTS decisions (
    session_id TEXT NOT NULL,
    id         TEXT NOT NULL,
    content    TEXT NOT NULL,
    files_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (session_id, id)
);
CREATE INDEX IF NOT EXISTS idx_decisions_session ON decisions (session_id, created_at);

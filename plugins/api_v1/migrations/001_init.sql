-- api.v1：会话与消息（M0 只做线性追加，消息树在 M1）
CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL DEFAULT '',
    model      TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id           TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    parent_id    TEXT,
    role         TEXT NOT NULL,
    content_json TEXT NOT NULL DEFAULT '[]',
    usage_json   TEXT,
    status       TEXT NOT NULL DEFAULT 'completed',
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_created ON sessions (created_at, id);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages (session_id, created_at, id);

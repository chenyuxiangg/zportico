CREATE TABLE IF NOT EXISTS todos (
    session_id TEXT NOT NULL,
    position   INTEGER NOT NULL,
    id         TEXT NOT NULL,
    content    TEXT NOT NULL,
    status     TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, position)
);
CREATE INDEX IF NOT EXISTS idx_todos_session ON todos (session_id, position);

-- Durable prompt context: runtime snapshots and workspace instructions.
-- Kept separate from messages so chat UI does not render synthetic context.
CREATE TABLE IF NOT EXISTS session_context (
    id         TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    source     TEXT NOT NULL,
    digest     TEXT NOT NULL,
    text       TEXT NOT NULL,
    order_no   INTEGER NOT NULL DEFAULT 100,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (session_id, kind, source)
);

CREATE INDEX IF NOT EXISTS idx_session_context_active
    ON session_context (session_id, active, order_no, source);

CREATE TABLE IF NOT EXISTS goals (
    session_id     TEXT PRIMARY KEY,
    objective      TEXT NOT NULL,
    phase          TEXT NOT NULL,
    rounds_started INTEGER NOT NULL DEFAULT 0,
    max_rounds     INTEGER,
    blocked_reason TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

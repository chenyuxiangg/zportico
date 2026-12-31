-- 持久上下文视图（docs/context-management-refactor.html §5）：模型可见的 surface
-- 从「每个 turn 临时裁剪」改成会话级持久状态。原文永远留在 messages /
-- session_log_events；这里只存当前生效的 checkpoint 与装配边界。
CREATE TABLE IF NOT EXISTS session_context_state (
    session_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 0,
    material_through_seq INTEGER NOT NULL DEFAULT 0,
    evidence_through_seq INTEGER NOT NULL DEFAULT 0,
    checkpoint_id TEXT,
    model TEXT,
    deployment TEXT,
    last_observed_tokens INTEGER,
    last_estimate_tokens INTEGER,
    observed_at_seq INTEGER,
    calibration REAL,
    calibration_samples INTEGER NOT NULL DEFAULT 0,
    anchors_json TEXT,
    pins_json TEXT,
    updated_at TEXT NOT NULL
);

-- checkpoint 只追加；active + 最近 K 版 superseded。写入在一个事务里完成，
-- 不存在 staged 中间态。
CREATE TABLE IF NOT EXISTS context_checkpoints (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    parent_id TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    legacy INTEGER NOT NULL DEFAULT 0,
    material_from_seq INTEGER NOT NULL DEFAULT 0,
    material_through_seq INTEGER NOT NULL DEFAULT 0,
    evidence_from_seq INTEGER NOT NULL DEFAULT 0,
    evidence_through_seq INTEGER NOT NULL DEFAULT 0,
    summary_md TEXT NOT NULL DEFAULT '',
    facts_json TEXT NOT NULL DEFAULT '[]',
    facts_format INTEGER NOT NULL DEFAULT 1,
    anchors_json TEXT,
    pins_json TEXT,
    summary_chars INTEGER NOT NULL DEFAULT 0,
    facts_chars INTEGER NOT NULL DEFAULT 0,
    trigger TEXT NOT NULL DEFAULT 'pressure',
    model TEXT,
    deployment TEXT,
    usage_json TEXT,
    tokens_before INTEGER,
    tokens_after INTEGER,
    window INTEGER,
    window_source TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(session_id, generation)
);

CREATE INDEX IF NOT EXISTS idx_context_checkpoints_session
    ON context_checkpoints(session_id, status, generation DESC);

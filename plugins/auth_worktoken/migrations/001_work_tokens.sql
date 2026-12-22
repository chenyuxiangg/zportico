-- 工作令牌：一份可复用的授权包。
CREATE TABLE IF NOT EXISTS work_tokens (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    grants_json  TEXT NOT NULL,
    enabled      INTEGER NOT NULL DEFAULT 1,
    expires_at   TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    created_by   TEXT NOT NULL DEFAULT 'local',
    version      INTEGER NOT NULL DEFAULT 1
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_work_tokens_name ON work_tokens (name);
CREATE INDEX IF NOT EXISTS idx_work_tokens_enabled ON work_tokens (enabled, expires_at);

-- 绑定：项目或会话；同一令牌对同一 scope 只绑一次。
CREATE TABLE IF NOT EXISTS work_token_bindings (
    token_id     TEXT NOT NULL REFERENCES work_tokens (id) ON DELETE CASCADE,
    scope_type   TEXT NOT NULL CHECK (scope_type IN ('project', 'session')),
    scope_id     TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    created_by   TEXT NOT NULL DEFAULT 'local',
    note         TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (token_id, scope_type, scope_id)
);

CREATE INDEX IF NOT EXISTS idx_work_token_bindings_scope
    ON work_token_bindings (scope_type, scope_id);
CREATE INDEX IF NOT EXISTS idx_work_token_bindings_token
    ON work_token_bindings (token_id);

-- 会话级设置：是否继承项目令牌（默认继承）。
CREATE TABLE IF NOT EXISTS work_token_session_settings (
    session_id      TEXT PRIMARY KEY,
    inherit_project INTEGER NOT NULL DEFAULT 1,
    updated_at      TEXT NOT NULL
);

-- 审计：只记判定与资源，不记密钥值。
CREATE TABLE IF NOT EXISTS authz_audit (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    at              TEXT NOT NULL,
    session_id      TEXT NOT NULL,
    root_session_id TEXT NOT NULL,
    request_id      TEXT NOT NULL DEFAULT '',
    call_id         TEXT NOT NULL DEFAULT '',
    resource_type   TEXT NOT NULL,
    resource        TEXT NOT NULL,
    action          TEXT NOT NULL,
    decision        TEXT NOT NULL,
    reason          TEXT NOT NULL DEFAULT '',
    rule            TEXT NOT NULL DEFAULT '',
    token_ids_json  TEXT NOT NULL DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_authz_audit_session ON authz_audit (session_id, at);
CREATE INDEX IF NOT EXISTS idx_authz_audit_decision ON authz_audit (decision, at);

-- 工作令牌可引用的凭证登记：界面「添加凭证」写值到 secrets.yaml 后在这里登记，
-- 令牌引用时不再依赖部署方预先配置 grantable_secrets（部署白名单降级为可选上限）。
-- 这里只存元数据，值仍在 secrets.yaml（0600），永不进库、永不回显。
CREATE TABLE IF NOT EXISTS work_credentials (
    name               TEXT PRIMARY KEY,
    platform           TEXT NOT NULL DEFAULT 'generic'
                             CHECK (platform IN ('github', 'gitlab', 'generic')),
    kind               TEXT NOT NULL DEFAULT 'api_key'
                             CHECK (kind IN ('pat', 'ssh', 'api_key')),
    label              TEXT NOT NULL DEFAULT '',
    created_by         TEXT NOT NULL DEFAULT 'local',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    last_verified_at   TEXT,
    last_verify_ok     INTEGER,
    last_verify_detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_work_credentials_platform ON work_credentials (platform);

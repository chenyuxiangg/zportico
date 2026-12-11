-- ADE M8：项目（对话集）绑定工作区与代码仓；会话可归属项目。
CREATE TABLE IF NOT EXISTS projects (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL DEFAULT '',
    workspace  TEXT NOT NULL,
    repo_url   TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

ALTER TABLE sessions ADD COLUMN project_id TEXT;
CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions (project_id, created_at);

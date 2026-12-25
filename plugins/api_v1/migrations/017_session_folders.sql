-- 会话目录（归档）：项目下的目录**只由系统创建**，用户不能建。
--
-- 每周日 23:00（北京时间）自动归档一次：把还没有归档的会话按「最后对话时间
-- 所在的周」放进对应目录。目录挂在项目下；不属于任何项目的普通对话进一个
-- scope = '' 的系统级周目录，这样每组会话都有明确归属，不会出现「没地方放」。
--
-- `scope` 用空串而不是 NULL：SQLite 的 UNIQUE 把多个 NULL 当互不相同，
-- 用 NULL 做「普通对话」会让同一个周目录被重复创建。
CREATE TABLE IF NOT EXISTS session_folders (
    id           TEXT PRIMARY KEY,
    -- 归属项目；'' = 不属于任何项目的普通对话（系统级周目录）。
    scope        TEXT NOT NULL DEFAULT '',
    -- 目录标识，同一 scope 内唯一：按周归档时是 '2026-W52'。
    key          TEXT NOT NULL,
    -- 界面显示名：'2026 年第 52 周'。
    label        TEXT NOT NULL,
    -- 目录种类；现在只有 archive（系统自动归档）。留字段给以后的手工目录。
    kind         TEXT NOT NULL DEFAULT 'archive',
    -- 这一周的开始（周一，北京时间日期 'YYYY-MM-DD'），用于排序。
    period_start TEXT,
    created_at   TEXT NOT NULL,
    UNIQUE (scope, key)
);

CREATE INDEX IF NOT EXISTS idx_session_folders_scope
    ON session_folders (scope, period_start DESC, created_at DESC);

-- 会话落在哪个目录；NULL = 活跃会话（不在归档里）。
ALTER TABLE sessions ADD COLUMN folder_id TEXT;
-- 归档时间（UTC ISO）；NULL = 活跃会话。重新对话时与 folder_id 一起清空。
ALTER TABLE sessions ADD COLUMN archived_at TEXT;

-- 列表按最后对话时间倒序（需求：会话按时间排序），游标也走这一列。
CREATE INDEX IF NOT EXISTS idx_sessions_updated
    ON sessions (updated_at DESC, id DESC);

-- 活跃列表（archived_at IS NULL）与目录内会话都要按时间倒序翻页。
CREATE INDEX IF NOT EXISTS idx_sessions_archived
    ON sessions (archived_at, updated_at DESC, id DESC);

-- 归档目录改成两级：周（第一层）→ 项目（第二层），会话挂在第二层上。
--
-- 017 只有一层「项目 + 周」目录，侧栏里只能一行一行平铺，看起来分不清哪一周
-- 有哪些项目。现在改成：
--
--   周目录   parent_id IS NULL，scope = ''，key = '2026-W10'，label = '2026 年第 10 周'
--   项目目录 parent_id = 周目录 id，scope = 项目 id（'' = 普通对话），key 仍是周 key，
--            label = 项目名（普通对话写 '普通对话'）
--
-- `key` 在子目录上继续存周 key：既保留了「同一项目 + 同一周只有一个目录」的幂等键，
-- 也让 017 时期的数据可以直接搬过来当子目录用。
--
-- SQLite 不能删表级 UNIQUE(scope, key) 约束，只能重建表。重建时顺手把旧的一层目录
-- 拆成「周父目录 + 项目子目录」，会话的 folder_id 指向子目录（id 保持不变，所以
-- sessions.folder_id 不用动）。

CREATE TABLE session_folders_v2 (
    id           TEXT PRIMARY KEY,
    -- 父目录：NULL = 周目录（第一层）；非 NULL = 某个周目录下的项目目录（第二层）。
    -- 不加外键：清理空目录由 prune_empty_folders 自底向上做，避免 ON DELETE CASCADE
    -- 在还有会话挂着的子目录上被误触发。
    parent_id    TEXT,
    -- 归属项目；'' = 不属于任何项目的普通对话。周目录这一列恒为 ''。
    scope        TEXT NOT NULL DEFAULT '',
    -- 周标识（'2026-W10'）：同一父目录下唯一，是归档幂等的键。
    key          TEXT NOT NULL,
    -- 界面显示名：周目录 '2026 年第 10 周'，项目目录是项目名 / '普通对话'。
    label        TEXT NOT NULL,
    -- 目录种类；现在只有 archive（系统自动归档）。
    kind         TEXT NOT NULL DEFAULT 'archive',
    -- 这一周的开始（周一，北京时间日期 'YYYY-MM-DD'），用于排序。
    period_start TEXT,
    created_at   TEXT NOT NULL
);

-- 第一层：每周只有一个周目录（key 唯一）。用部分索引而不是表级 UNIQUE：
-- SQLite 的 UNIQUE 把多个 NULL 当互不相同，parent_id IS NULL 的行会重复。
INSERT INTO session_folders_v2
    (id, parent_id, scope, key, label, kind, period_start, created_at)
SELECT 'fold_wk_' || key,
       NULL,
       '',
       key,
       MAX(label),
       'archive',
       MIN(period_start),
       MIN(created_at)
  FROM session_folders
 GROUP BY key;

-- 第二层：旧的一层目录原样变成子目录，id 不变（sessions.folder_id 继续有效）。
-- 名字换成项目名，查不到项目就退回旧标签，至少不会显示为空。
INSERT INTO session_folders_v2
    (id, parent_id, scope, key, label, kind, period_start, created_at)
SELECT f.id,
       'fold_wk_' || f.key,
       f.scope,
       f.key,
       CASE
           WHEN f.scope = '' THEN '普通对话'
           ELSE COALESCE((SELECT p.name FROM projects p WHERE p.id = f.scope), f.label)
       END,
       f.kind,
       f.period_start,
       f.created_at
  FROM session_folders f;

DROP TABLE session_folders;
ALTER TABLE session_folders_v2 RENAME TO session_folders;

-- 周目录：key 全局唯一（同一周只能有一个父目录）。
CREATE UNIQUE INDEX IF NOT EXISTS idx_session_folders_week
    ON session_folders (key) WHERE parent_id IS NULL;

-- 项目目录：同一周内同一项目只有一个（归档重跑 / 补跑幂等）。
CREATE UNIQUE INDEX IF NOT EXISTS idx_session_folders_child
    ON session_folders (parent_id, scope) WHERE parent_id IS NOT NULL;

-- 列目录：先按父目录分组，再按周先后倒序。
CREATE INDEX IF NOT EXISTS idx_session_folders_tree
    ON session_folders (parent_id, period_start DESC, created_at DESC);

-- ADE：会话工作区与 worktree（docs/design/ade-design-v1.html §5 迁移 003）
-- workspace 是本会话的根目录（worktree 路径或普通目录）；
-- repo/branch/base_ref 在会话绑定仓库时记录；worktree_status 取
-- none / active / merged / degraded（建 worktree 失败降级为目录工作区）。
ALTER TABLE sessions ADD COLUMN workspace TEXT;
ALTER TABLE sessions ADD COLUMN repo TEXT;
ALTER TABLE sessions ADD COLUMN branch TEXT;
ALTER TABLE sessions ADD COLUMN base_ref TEXT;
ALTER TABLE sessions ADD COLUMN worktree_status TEXT NOT NULL DEFAULT 'none';

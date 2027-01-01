-- 全量重摘标记：同一 material range 只允许重摘一次（§6.5）。
ALTER TABLE context_checkpoints ADD COLUMN recount INTEGER NOT NULL DEFAULT 0;

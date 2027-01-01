-- P3：退化标记。只做诊断与暂停 goal，绝不自动 reset 上下文。
ALTER TABLE session_context_state ADD COLUMN filler_degraded_streak INTEGER NOT NULL DEFAULT 0;
ALTER TABLE session_context_state ADD COLUMN filler_degraded_total INTEGER NOT NULL DEFAULT 0;
ALTER TABLE session_context_state ADD COLUMN poisoned INTEGER NOT NULL DEFAULT 0;
ALTER TABLE session_context_state ADD COLUMN poisoned_at TEXT;

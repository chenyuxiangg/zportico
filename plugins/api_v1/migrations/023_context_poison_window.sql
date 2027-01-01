-- P3：poisoned 的「10 轮内再次命中」窗口：记录上一次退化轮次。
ALTER TABLE session_context_state ADD COLUMN filler_last_degraded_turn INTEGER;

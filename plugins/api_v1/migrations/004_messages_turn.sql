-- ADE M4-a：消息按轮分组（docs/design/ade-design-v1.html §5 迁移 004）
-- turn_id 与 session_events.turn_id 同源，界面按轮展示与回放。
ALTER TABLE messages ADD COLUMN turn_id TEXT;
CREATE INDEX IF NOT EXISTS idx_messages_turn ON messages (session_id, turn_id, seq);

-- api.v1：会话条目扩展到工具调用与结果（H-3）
--
-- 工具调用必须与结果成对地进历史，否则下一次请求厂商会直接 400。
-- item_type 区分条目种类，meta_json 放 call_id / name / arguments / vendor；
-- seq 是会话内单调序号——同一轮里连续写入的条目 created_at 可能相同，
-- 只按时间排序会打乱「调用 → 结果」的顺序。
ALTER TABLE messages ADD COLUMN item_type TEXT NOT NULL DEFAULT 'message';
ALTER TABLE messages ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE messages ADD COLUMN seq INTEGER;

UPDATE messages SET seq = rowid WHERE seq IS NULL;

CREATE INDEX IF NOT EXISTS idx_messages_session_seq ON messages (session_id, seq);

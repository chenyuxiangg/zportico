-- 会话级单调序号：事件流的同步游标（对齐 docs/session-sync-plan.md §5.1）
--
-- 现有 seq 是**轮内**序号，还混用负数与 1_000_000 / 1_001_000 两套偏移基数，
-- 跨轮不可比较；created_at 在轨迹事件批量落库时会撞同一毫秒。多端同步需要
-- 一个「一个会话内严格递增、可用大于号追积压」的游标，因此新增一列。
ALTER TABLE session_events ADD COLUMN stream_seq INTEGER;

-- 回填：按「落库时间 → 轮内 seq → id」排序，保证历史会话也有确定顺序
WITH ordered AS (
  SELECT id, ROW_NUMBER() OVER (
           PARTITION BY session_id ORDER BY created_at ASC, seq ASC, id ASC
         ) AS rn
  FROM session_events
)
UPDATE session_events
   SET stream_seq = (SELECT rn FROM ordered WHERE ordered.id = session_events.id)
 WHERE stream_seq IS NULL;

-- 唯一索引同时兜住「MAX+1 取号」的并发写：撞号会直接报错而不是静默乱序
CREATE UNIQUE INDEX IF NOT EXISTS idx_session_events_stream
    ON session_events (session_id, stream_seq);

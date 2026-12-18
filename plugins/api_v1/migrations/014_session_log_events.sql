-- 会话日志：一份 append-only 真源（对齐 DSH 的 SessionEvent 日志，阶段 5）
--
-- 背景（docs/dsh-alignment-spec.md §0、§2.1）：Portico 现在有**两份真相**——
-- `messages` 业务表行（模型历史）与 `session_events` 事件流（回放/同步）。两份
-- 各自演进，任何一处漏写就永久不一致，且没有权威来源可以裁决。
--
-- 本迁移把「模型历史」收进日志：新表 `session_log_events` 每事件一行，会话内
-- `log_seq` 严格递增，键 `(session_id, log_seq)`；`messages` 降级为**可重建的
-- 派生投影**（由 `derive_messages()` 全量重建，不再作为真源）。
--
-- 与 `session_events` 的分工：
--   * `session_events`：同步/回放/轨迹的事件流，承载流式增量与状态事件，
--     前端按 `stream_seq` 追积压。**保留不动**（判据 12–14 不改变它的语义）。
--   * `session_log_events`：模型历史的真源，只承载「进历史」的语义事件
--     （user/message、assistant/message、tool/call、tool/result、
--     assistant/attempt、turn/start、turn/end、approval/asked|decided …）。
--     流式增量（text.delta 之类）**不进**这份日志——它们由 attempt 收口。
--
-- 为什么另起一张表而不是复用 `session_events` 加列：两边的 seq 语义不同
-- （轮内 seq / 会话级 stream_seq / 日志级 log_seq 三者互不相等），挤进一张表
-- 会逼着所有读取方按 type 分支猜测该用哪一列排序，且 `session_events` 的
-- 「未知类型拒绝整份日志」规则会把流式事件也拖进来判。

CREATE TABLE IF NOT EXISTS session_log_events (
    id           TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    -- 会话内严格递增；由 store.append_log_event 在事务里取 MAX+1。
    log_seq      INTEGER NOT NULL,
    -- 所属轮次；状态事件（改名、审批…）落在合成轮次 'state'。
    turn_id      TEXT NOT NULL,
    -- DSH 十三种核心事件 + Portico 扩展（agent/inbox/*、approval/* …）。
    type         TEXT NOT NULL,
    -- 事件载荷；模型历史相关的字段（role/content/meta/…）都在这里。
    payload_json TEXT NOT NULL DEFAULT '{}',
    -- 幂等标识：客户端重试带同一个 rpcId 时据此判重（判据见阶段 5 的 rpcId）。
    rpc_id       TEXT,
    created_at   TEXT NOT NULL
);

-- 会话内序号唯一：追加时撞号会直接报错，而不是静默乱序（对齐 DSH 的 (segment, seq) 键）。
CREATE UNIQUE INDEX IF NOT EXISTS idx_session_log_seq
    ON session_log_events (session_id, log_seq);

-- rpcId 幂等：同一会话内一个 rpcId 只能对应一条事件。NULL 不参与唯一性
-- （SQLite 的唯一索引允许多个 NULL），所以只有显式带 rpcId 的写入受约束。
CREATE UNIQUE INDEX IF NOT EXISTS idx_session_log_rpc
    ON session_log_events (session_id, rpc_id);

-- 按轮次取事件（回放、对账）。
CREATE INDEX IF NOT EXISTS idx_session_log_turn
    ON session_log_events (session_id, turn_id, log_seq);

-- 按类型取事件（派生历史只要 message / tool 系列，不想全表扫）。
CREATE INDEX IF NOT EXISTS idx_session_log_type
    ON session_log_events (session_id, type, log_seq);

-- 派生投影的版本戳（判据 12）：版本不符或缺失时打开后删除重建。
-- 存在 meta 表里而不是 schema 版本里，是因为它描述的是**派生结果**的格式，
-- 与建表 DDL 无关——换一版 derive_messages 就要重建一次，DDL 可以完全不变。
CREATE TABLE IF NOT EXISTS derived_state (
    session_id TEXT NOT NULL,
    name       TEXT NOT NULL,           -- messages | inbox | …
    version    TEXT NOT NULL,           -- 派生器版本（DERIVE_VERSION）
    built_at   TEXT NOT NULL,
    row_count  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, name)
);

-- 已提交请求（rpcId 幂等，阶段 5 的遗留项 ①）：重试同一个 requestId 时直接返回
-- 原接受结果，不再多落一条用户消息。
CREATE TABLE IF NOT EXISTS submitted_requests (
    session_id   TEXT NOT NULL,
    rpc_id       TEXT NOT NULL,
    turn_id      TEXT NOT NULL,
    -- 原接受结果的完整响应体（JSON），重试时原样回放。
    response_json TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL,
    PRIMARY KEY (session_id, rpc_id)
);

-- 会话写者租约（判据 13）：每会话单写者。
-- 持租约者才能写 session_log_events / 派生投影；过期后可被新写者接管
-- （进程崩溃不会永久锁死会话）。expires_at 用 ISO 时间串，与库内其他时间一致。
CREATE TABLE IF NOT EXISTS session_writers (
    session_id TEXT PRIMARY KEY,
    owner      TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

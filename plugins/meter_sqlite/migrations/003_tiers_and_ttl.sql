-- 缓存写入按 TTL 拆两档（Kimi / Anthropic 会分开回报）：5min 与 1h 单价不同，
-- 混在一个 cache_write_tokens 里只能按其中一档算，钱会算错。历史行留 NULL：
-- 当时没拆，按 cache_write_tokens 整笔算（口径写在 price_version 里）。
ALTER TABLE usage_events ADD COLUMN cache_write_5m_tokens INTEGER;
ALTER TABLE usage_events ADD COLUMN cache_write_1h_tokens INTEGER;

-- 对账用的快照表：`portico usage reprice` 按新价目表重算历史明细，结果追加在这里。
-- 只追加不 UPDATE —— usage_events 是当时的账，cost_snapshots 是「按某个价目表版本
-- 重算一遍会是多少」，两份并排看才能发现价目表错在哪。
CREATE TABLE cost_snapshots (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id   TEXT NOT NULL,              -- 指向 usage_events.request_id
  price_version TEXT NOT NULL,             -- 重算用的价目表版本（含 tier 规则版本）
  cost_usd     REAL,                       -- 重算结果；NULL 表示这份表里该型号没价
  cost_currency TEXT,
  created_at   TEXT NOT NULL               -- 本次重算的落库时间（ISO8601 UTC）
);

CREATE INDEX idx_cost_snapshots_request ON cost_snapshots(request_id);
CREATE INDEX idx_cost_snapshots_version ON cost_snapshots(price_version, created_at);
-- 同一份价目表版本对同一条明细只留一份快照：重复跑 reprice 不会灌进一堆同值行
-- （INSERT OR IGNORE 依赖它）。换了价目表版本才有新的快照，两份并排看。
CREATE UNIQUE INDEX idx_cost_snapshots_unique ON cost_snapshots(request_id, price_version);

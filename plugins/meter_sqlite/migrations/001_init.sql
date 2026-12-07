-- meter.sqlite 的库结构（设计文档 §07）。
-- usage_events 只追加不更新；usage_daily 在每次写入后增量维护。

CREATE TABLE usage_events (
  request_id   TEXT PRIMARY KEY,
  ts           TEXT NOT NULL,              -- ISO8601 UTC
  trace_id     TEXT, conversation_id TEXT, task_id TEXT, node_id TEXT,
  client       TEXT,                       -- claude-code / cursor / script …
  endpoint     TEXT,                       -- chat.completions / messages / responses / embeddings
  alias        TEXT, provider TEXT NOT NULL, model TEXT NOT NULL,
  input_tokens INTEGER, output_tokens INTEGER, reasoning_tokens INTEGER,
  cached_tokens INTEGER, cache_write_tokens INTEGER,
  usage_source TEXT NOT NULL,              -- provider | estimated
  cost_usd     REAL, price_version TEXT,
  injected_memory_tokens INTEGER, injected_kb_tokens INTEGER,
  ttft_ms INTEGER, latency_ms INTEGER, status TEXT, retries INTEGER
);

CREATE INDEX idx_usage_ts ON usage_events(ts);
CREATE INDEX idx_usage_model ON usage_events(alias, provider, model, ts);

CREATE TABLE usage_daily (                   -- 每日汇总，报表直接读它
  day TEXT, alias TEXT, provider TEXT, model TEXT, client TEXT, task_id TEXT,
  requests INTEGER, input_tokens INTEGER, output_tokens INTEGER,
  cached_tokens INTEGER, cost_usd REAL, avg_ttft_ms REAL, p95_latency_ms REAL, errors INTEGER,
  PRIMARY KEY (day, alias, provider, model, client, task_id)
);

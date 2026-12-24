-- 每一行账单都要带币种：价目表可以换成 USD 计价，报表不能靠猜。
-- 历史行留 NULL（当时口径是 USD），新行写入 meter 配置的 currency。
ALTER TABLE usage_events ADD COLUMN cost_currency TEXT;
ALTER TABLE usage_daily ADD COLUMN cost_currency TEXT;

-- 「未配价的请求数」：cost_usd 为 NULL 表示「没价」，与「免费」（0）必须区分。
-- 汇总里有这一列，界面才能说清「总额里还差几条没算」。
ALTER TABLE usage_daily ADD COLUMN unpriced_requests INTEGER NOT NULL DEFAULT 0;

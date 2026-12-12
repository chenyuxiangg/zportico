-- agent.graph：会话图运行态的累计用量（P1 预算）。
ALTER TABLE session_graphs ADD COLUMN usage_json TEXT;

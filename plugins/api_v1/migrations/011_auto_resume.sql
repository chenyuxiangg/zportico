-- 自动续跑（对齐 DSH 的 session-auto-resume）：运行中标记 + settle 标志 + 恢复报告。
--
-- marker 在 turn.start 时写入、正常 turn.end 时删除；进程崩溃/被 dispose 时留下。
-- settled 记录上一进程是否稳定运行过 settleMs，用于区分普通重启与崩溃循环。
-- runs.items_json 保存每次重启的恢复项与状态，供 Web 恢复卡跨刷新/重启展示。

CREATE TABLE IF NOT EXISTS session_auto_resume (
    session_id       TEXT PRIMARY KEY,
    turn_id          TEXT NOT NULL,
    title            TEXT NOT NULL DEFAULT '',
    opened_at        TEXT NOT NULL,
    awaiting_decision INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS auto_resume_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auto_resume_runs (
    id               TEXT PRIMARY KEY,
    started_at       TEXT NOT NULL,
    previous_settled INTEGER NOT NULL,
    closed_at        TEXT,
    items_json       TEXT NOT NULL DEFAULT '[]'
);

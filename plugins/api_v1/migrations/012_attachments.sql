-- 会话附件（对齐 DSH 的 attachment）：上传即落盘 + 记元数据，消息里只存引用。
--
-- 为什么消息里不直接塞 base64：一次 4 MB 的截图进 content_json 会让每次
-- `/messages` 分页、每次会话同步流都拖着几 MB；而模型侧要的是 data URL，
-- 两者要求相反。做法是：库里存 `vendor.attachment_id` 引用，请求时再按引用
-- 现读现转（见 portico_api_v1_attachments.expand_parts）。
--
-- path 相对 `storage.files`（默认 config/data/files）；删除会话时行随外键级联消失，
-- 磁盘字节由 api.v1 的 delete_session 顺手清掉。
CREATE TABLE IF NOT EXISTS attachments (
    id             TEXT PRIMARY KEY,
    session_id     TEXT NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    filename       TEXT NOT NULL DEFAULT '',
    mime_type      TEXT NOT NULL DEFAULT 'application/octet-stream',
    kind           TEXT NOT NULL DEFAULT 'file',   -- image / text / file
    size           INTEGER NOT NULL DEFAULT 0,
    sha256         TEXT NOT NULL DEFAULT '',
    path           TEXT NOT NULL,
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attachments_session
    ON attachments (session_id, created_at, id);

-- 收件箱也要能带附件：会话正忙时排队的消息不再只剩正文。
-- （009 建表时只有 text；这里补一列存完整的 items JSON，老行留空按纯文本处理。）
ALTER TABLE session_inbox ADD COLUMN items_json TEXT;

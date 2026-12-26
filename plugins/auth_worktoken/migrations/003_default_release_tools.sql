-- 发布工具拆成 git_merge / git_push_main / git_tag 后，默认令牌要跟着补上；
-- 同时移除已删除的 ship。只改名为 default 的令牌，其它令牌保持原样。
-- 没有默认令牌（新装实例）时这条 UPDATE 是空操作：新令牌在界面上仍默认全选。
UPDATE work_tokens
SET grants_json = json_set(
        grants_json,
        '$.tools.allow',
        json((
            SELECT json_group_array(tool)
            FROM (
                SELECT value AS tool
                FROM json_each(json_extract(work_tokens.grants_json, '$.tools.allow'))
                WHERE value NOT IN ('ship', 'git_merge', 'git_push_main', 'git_tag')
                UNION ALL
                SELECT 'git_merge'
                UNION ALL
                SELECT 'git_push_main'
                UNION ALL
                SELECT 'git_tag'
            )
        ))
    ),
    updated_at = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'),
    version = version + 1
WHERE name = 'default'
  AND json_type(grants_json, '$.tools.allow') = 'array';

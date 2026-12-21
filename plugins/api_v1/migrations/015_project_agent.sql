-- 项目级沙箱权限覆盖：`projects.agent_json` 存一个 JSON 对象。
--
-- 只存「项目自己设的那几个字段」（bash_sandbox / sandbox_network /
-- approval_mode / auto_approve / secret_masks），没设的字段留空 = 继承
-- 全局 `agent` 段。空对象 `{}` 与 NULL 等价，都表示「完全继承」。
--
-- 不复用 sessions 上的列：一个项目下所有会话共用同一份边界，改一次全生效；
-- 也不写进 portico.yaml——那个文件是部署方的，不该被项目增删。
ALTER TABLE projects ADD COLUMN agent_json TEXT;

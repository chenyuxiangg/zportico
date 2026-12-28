-- 项目共享环境区（docs/shared-env.md）：记录会话 attach 到的环境区、代际与变量。
-- NULL = 该会话没有接共享环境（旧会话、非项目会话，或环境区关闭）。
ALTER TABLE sessions ADD COLUMN env_json TEXT;

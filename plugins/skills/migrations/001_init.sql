-- skills：启停覆盖（默认启用；这里只记被用户改过的）
CREATE TABLE IF NOT EXISTS skill_settings (
    name       TEXT PRIMARY KEY,
    enabled    INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

---
name: ade-test
description: ADE/Portico 的质量门：pytest、ruff、tsc、vitest 的命令、顺序与常见失败处理。
license: 项目自有
---

# 质量门

后端（仓库根）：

```bash
.venv/bin/python -m pytest tests -q        # 契约与端到端
.venv/bin/python -m ruff check src plugins tests
.venv/bin/portico plugin check             # 清单/钩子/能力/依赖环
```

前端（`web/`）：

```bash
npx tsc --noEmit
npx vitest run
npm run build
```

## 顺序

1. 先跑受影响面最小的测试（单文件），再跑全量。
2. 全量失败时先看第一个 FAIL（后面的常是连锁反应）。
3. 修完复跑同一组命令；不要只跑新写的测试就宣布通过。

## 常见失败

- `plugin check` 报钩子不一致：代码里的 `@hook` 集合必须与 `plugin.toml` 的 `[hooks]` 一致。
- 前端 `tsc` 报 `turn_id` / 新字段缺失：先改 `web/src/api/types.ts`，再改组件。
- pytest 里 SQLite 锁：测试并发写同一 data_dir；用独立 tmp_path。
- 迁移重复执行报 `duplicate column`：迁移脚本必须幂等写在 `_portico_migrations` 之外（框架已记录版本，重复多半是手改过库）。

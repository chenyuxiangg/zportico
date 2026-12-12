# ZPortico 自开发闭环开发计划

目标：让 ZPortico 能在隔离 worktree 里修改自己、跑完整质量门、在真实浏览器里验证、
人工确认后合并并部署；任何阶段都不放宽现有审批与安全边界。

## 当前状态

已具备：

- 项目/worktree 隔离、diff/合并/质量门框架
- 文件工具 + bash 沙箱 + 审批
- git_sync（宿主机 fetch + 合并当前 worktree）
- git_push（宿主机推送）
- 轨迹/用量/活动状态/停止

关键缺口：

| 优先级 | 缺口 | 现状 |
| --- | --- | --- |
| P0 | 沙箱密钥隔离 | 已完成：线上 SECRET_BLOCKED / CONFIG_BLOCKED |
| P0 | self_dev 约束 | 已完成：目标仓库 + 强制质量门 |
| P0 | dev 工具链 | 已完成：`:dev` 镜像带 pytest/node/npm，CI 测试通过 |
| P0 | 真实质量门 | 已完成：pytest/tsc/vitest/build 线上 PASS |
| P0 | 浏览器 E2E | 进行中：脚手架 3 passed，审批恢复 fixme |
| P1 | agent self_check | 已完成：线上工具实测 PASS |
| P1 | 隔离预览 | 无临时实例/端口/浏览器预览 |
| P1 | CI 测试 | workflow 只 build/push，无 pytest/vitest/e2e |
| P2 | 自部署/回滚 | 人工 update.sh；无 canary/健康回滚 |
| P2 | 日志/健康查询 | agent 无宿主机日志工具 |

## 阶段

### Stage 0：安全与约束（已完成）

- [x] bwrap mask `/data`、`/app/config`、`~/.ssh`
- [x] self_dev 开启时强制至少一条 quality_gate_commands
- [x] self_dev 目标仓库限制（只允许配置的 self repo）
- [ ] 非 root / 进一步最小化沙箱可读范围
- [x] 文档与验收（本文件）

验收：沙箱内 `test -r /data/secrets.yaml` 为 blocked；self_dev 空门禁无法开启/合并。

### Stage 1：dev 工具链与真实质量门（已完成，2026-12-12）

- dev 镜像/工具链：pytest、ruff、node、npm、Playwright Chromium
- worktree 可跑后端与前端测试（缓存依赖，避免每轮联网）
- 配置真实质量门命令（pytest/ruff/tsc/vitest/build）
- 合并前强制 gate；失败时 agent 继续修
- [x] CI 增加 dev 镜像测试（pytest/tsc/vitest）并推送 `:dev`
- [x] 质量门按 self_dev_repo 作用域隔离
- [x] 线上切 `:dev`，quality gates 配置完成；self_check 实测 PASS
  （pytest 153s、tsc 6.9s、vitest 2.6s、build 12.1s）

验收：agent 在 worktree 跑完整门禁全绿后，才能请求合并。

### Stage 2：浏览器 E2E 与隔离预览

- [x] Playwright 脚手架 + 假 LLM + 临时 data/config
- [x] 覆盖登录、发消息、审批卡出现、批准后继续（3 passed）
- [x] 审批后恢复（假 LLM 用 function_call_output 识别工具结果，本地 3 passed）
- [x] 刷新滚动、轨迹、重命名、设置移动端、项目同步（7 条 E2E）
- [x] 项目同步 E2E
- [x] `npm run e2e` 进 CI（dev 镜像 Chromium + 7 条 E2E，v0.1.32 实测 success）
- [x] 隔离 E2E 预览（临时 data + 假 LLM + 真实浏览器，验证 worktree src）

验收：UI 改动在合并前能真实浏览器跑通；截图/失败 trace 可查。

### Stage 3：agent self_check + 隔离预览（已完成）

- [x] 审批工具 `self_check`：宿主机跑 quality_gate_commands
- [x] 返回结构化结果；失败摘要回灌 agent
- [x] 隔离 E2E 预览：临时 data/假 LLM/真实 Chromium，验证 worktree src；self_check 线上 PASS
- [x] 预览通过质量门命令 e2e 启停，不接生产数据/端口

验收：agent 自己触发检查、根据失败继续修，人工只做最终合并。

### Stage 4：自部署与恢复（脚本/回滚已验证）

- [x] 宿主机 `scripts/update-rollback.sh`（人工确认）
- [x] 健康检查失败自动回滚（隔离 compose 实测）
- [ ] 日志/健康查询工具、canary（后续增强）

验收：自开发变更可安全上线并回滚。

## 顺序原则

1. 先安全，再自动化；不为了自开发放宽网络/文件边界。
2. 每一次合并都必须有可重复的质量门；门禁为空视为不通过。
3. 浏览器 E2E 与 API 测试同等重要；UI-only bug 必须能在 CI 复现。
4. 自部署默认人工确认，不做无人值守上线。

### Stage 1 工具链落地

- Docker `dev` target：pytest、pytest-asyncio、ruff、Node 22/npm、前端 node_modules、`tests/`。
- 生产默认目标保持 `release`（runtime），不把测试工具打进线上镜像。
- 正确质量门命令（在 worktree 中）：
  - `PYTHONPATH=src python -m pytest tests -q`
  - `python -m ruff check src plugins tests`
  - `ln -sfn /app/web/node_modules web/node_modules && cd web && npx tsc --noEmit`
  - `cd web && npx vitest run`
  - `cd web && npm run build`
  - `cd web && PLAYWRIGHT_CHROMIUM=/usr/bin/chromium npx playwright test`（隔离 E2E 预览，使用 worktree src）

### Stage 4 起步：发布回滚

- 新增宿主机 `scripts/update-rollback.sh`：pull → up → 健康检查 → 失败回滚。
- 自部署保持人工确认：agent 没有 Docker socket，不直接上线。

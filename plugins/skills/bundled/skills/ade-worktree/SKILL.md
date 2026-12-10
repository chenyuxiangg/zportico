---
name: ade-worktree
description: 每会话一个 git worktree 的分支、提交与合并 SOP。改代码、提交、准备合并时用。
license: 项目自有
---

# Worktree 分支与合并 SOP

ADE 的每个会话都有自己的 git worktree 与分支 `ade/<session-id>`；工作区路径就是
worktree 根。主分支永远保持可运行。

## 改代码前

1. `bash: git status --short` 确认工作区干净；不干净先问清楚再动。
2. `bash: git log --oneline -3` 看最近提交，避免覆盖别人的改动。
3. 先 `grep` / `read` 摸清相关文件，再动手。

## 提交

- 只提交本次任务相关的文件：`git add <具体文件>`，不要 `git add -A` 扫进无关改动。
- 提交信息用仓库约定的格式（见根目录 `AGENTS.md` / 既有提交），不要加 `feat:` 前缀。
- 一次任务可以多次提交；颗粒度以“能独立回滚”为准。

## 合并前（质量门）

1. `pytest`（后端）/ `ruff check`（后端静态检查）/ `npx tsc --noEmit`（前端类型）/ `vitest`（前端单测）。
2. 失败就修，直到全绿；不许把失败测试改成 skip 混过去。
3. 确认没有把运行中服务的配置、密钥、数据目录写进提交。

## 合并

- 合并由用户在 ADE 界面点「合并到 main」触发（后端跑 `git merge --no-ff`）；agent 不自动合并、不 `git push`。
- 合并后主分支可见改动；热重载 / 重启由用户或 M6 的质量门链路负责。
- 合并前必须让用户看到 diff 统计（文件数、增删行数）再确认。

## 禁区

- 不修改主仓库（非当前 worktree）里的文件。
- 不对运行中的服务做“就地重启”类操作；不删 `.git`、不 force push。
- 不提交密钥、`.env*`、`*.pem`；这些文件默认被工具拒绝。

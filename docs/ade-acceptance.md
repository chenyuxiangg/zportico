# ADE 验收清单与演示脚本

> 依据：`docs/design/ade-design-v1.html` §8 的 9 条验收项。
> 状态日期：2026-12-10。证据命令都在仓库根执行；「部分」表示机制已就绪但缺外部条件。

## 1. 逐条状态

| # | 验收项 | 状态 | 证据 / 缺口 |
|---|---|---|---|
| 1 | 沙箱：工作区外读写拒绝、未批准命令不执行、bash 超时可杀 | 部分 | `WorkspaceFS` 围栏（`tests/kernel/test_workspace_fs.py` 26 例）、审批门（`tests/plugins/api_v1/test_api_v1_tools.py`）；zgraph-tool-exec 已构建并随包分发（`plugins/tools_code/bin/`，v0.5.0，SHA256 `477b3690…`），真实集成测试验证 version/list、read/glob/grep、write/edit 与 jail 逃逸拒绝（`test_zgraph_real.py`）；bash 的 Seatbelt 用例需要**非沙箱宿主**：当前开发会话本身跑在 Seatbelt 里，嵌套沙箱下 helper 不注册 bash（测试自动 skip），用户在普通终端启动网关即可实测 |
| 2 | Web：浏览器完成全部操作，无需命令行 | 通过 | 对话/审批/diff/文件树/Worktree/合并/设置/轨迹/用量全部在 Web；`docs/assets/ade-ui-*.png` |
| 3 | UI：与效果图一致、light/dark 可切、深色开关由 ADE 自己实现 | 部分 | v2 token + 三栏壳 + 工具卡 + 审批 + 设置页截图验收；主题开关已实现（`web/src/lib/theme.ts`、设置页「外观」）；「ADE 改出深色开关」作为自闭环演示待真实模型跑 |
| 4 | 轨迹：任意任务可按 turn/step 回放，工具耗时与 token 可查 | 通过 | 事件 `turn.start/step.start/step.end/tool.call/tool.result/turn.end`（`tests/plugins/api_v1/test_api_v1_trajectory.py` 7 例）；轨迹页截图 `docs/assets/ade-ui-trajectory.png` |
| 5 | token：每 turn 与会话总量可核对 | 通过 | `GET /sessions/{id}/usage/turns`（按 turn 聚合 + step 数 + 总计）；用量页截图 `docs/assets/ade-ui-usage-turns.png` |
| 6 | 设置：增删厂商/改别名/密钥，保存即生效、不回显 | 通过 | H-4 配置写入器与 `/settings` 系列端点；agent 段（允许目录/默认工作区/worktree 根/轮数/bash 开关）可在界面编辑，走 `PUT /settings/agent` 与唯一写入器（语义校验 + `.bak` + 原子写 + 插件重读），密钥仍只写不回显；测试见 `test_api_v1_settings.py` / `test_settings.py` |
| 7 | worktree：每会话一分支，发布/删除可用，主分支可运行 | 通过 | `tests/plugins/api_v1/test_api_v1_worktree.py` 13 例；发布闭环 `POST /ship` 与分步发布工具（`test_api_v1_ship.py` 12 例） |
| 8 | 手机：iPhone 15 Safari 完成提问→审批→看 diff→查轨迹/用量 | 部分 | 393×852 DPR2 mobile 仿真下无横向溢出、抽屉/右栏/审批可用（`docs/assets/ade-ui-mobile-*.png`）；真机 Safari 与键盘弹起未手测 |
| 9 | 自闭环：用 ADE 在 zportico 仓库里新增小功能，改代码→测试→构建→合并→推送→打 tag→热重载 | 部分 | agent 分步工具 `git_merge` / `git_push_main` / `git_tag` + 插件热重载已接线；发布前检查由项目根 AGENTS.md 约定，真实模型驱动的一整轮待 API Key（演示脚本见 §2） |

## 2. 自闭环演示脚本（需要可用模型密钥）

1. 启动：`uv run portico serve`，浏览器开 `http://127.0.0.1:8787`。
2. 设置页添加厂商（provider / base_url / `${secret:NAME}`）与密钥，选默认模型，保存（应显示写入路径、备份与重载结果，无需重启）。
3. 新建会话：工作区选 `zportico` 仓库 → 自动出现 `ade/<session>` 分支，右栏 Worktree 显示 0 提交。
4. 提问：「给设置页加一个深色模式开关，并补一个前端测试；UI 规范参考 ade-ui 技能」。
5. 观察：模型先 `skill` 加载 `ade-ui`（轨迹里能看到 tool.call/result），然后 `grep`/`read`；`write`/`edit` 弹审批（允许一次 / 本会话始终允许 / 拒绝），批准后在工具卡展开看 diff。项目名旁的文件图标可编辑项目根 `AGENTS.md`，保存后下一轮立即生效（无需重启）。
6. `bash` 跑 `pytest -q` 与 `npx vitest run`（弹审批）；轨迹页核对每步耗时、TTFT、token。
7. 让 agent 按项目根 `AGENTS.md` 的发布清单跑检查（pytest / ruff / tsc / vitest / build）；不绿就继续修。
8. 让 agent 依次调 `git_merge`、`git_push_main`、`git_tag`（都会弹审批）：`merge --no-ff` → push origin → 打下一个 `vX.Y.Z` tag 并推送（触发 CI）；返回里列出重载的插件与需要重启/构建的提示。
9. 前端改动执行 `cd web && npm run build`（或按提示重启网关），刷新页面看到新的深色模式开关。
10. 会话删除：有未合并提交时要求 `confirm=true`；确认后移除 worktree、保留分支。

## 3. 界面证据

- 三栏壳（浅色）：`docs/assets/ade-ui-shell-light.png`
- 对话 + 工具卡 + 审批：`docs/assets/ade-ui-chat-tools.png`
- Worktree 变更与 diff：`docs/assets/ade-ui-worktree.png`（质量门/合并按钮已移除，发布由 agent 的分步工具完成）；变更文件按目录分层、列表独立滚动：`docs/assets/ade-ui-worktree-grouped.png`
- 轨迹：`docs/assets/ade-ui-trajectory.png`；用量：`docs/assets/ade-ui-usage-turns.png`
- 文件树 / Worktree / 设置（含技能）：`docs/assets/ade-ui-files.png`、`ade-ui-worktree.png`、`ade-ui-settings-skills.png`
- 文件内容查看器（行号、折行开关、复制/下载）与文件树选中态：`docs/assets/ade-ui-file-viewer.png`、`ade-ui-files-selected.png`
- 设置页重构（左导航 + 单行列表 + 展开编辑）：`docs/assets/ade-ui-settings-models.png`、`ade-ui-settings-vendor-edit.png`、`ade-ui-settings-sandbox.png`
- 输入框聚焦（无边框高亮）：`docs/assets/ade-ui-composer-focus.png`、`ade-ui-input-focus.png`（服务商 API Key 输入框，计算样式为 outline none / 中性边框）
- 请求覆盖入口（图标化）：`docs/assets/ade-ui-override-icon.png`（2026-12-15 起该入口已移除，见 §14）
- ZPortico 品牌与无发送按钮的输入条：`docs/assets/ade-ui-chat-brand.png`、`ade-ui-settings-brand.png`
- 聊天页/模型菜单/设置（精简版）：`docs/assets/ade-ui-chat-clean.png`、`ade-ui-model-menu-clean.png`、`ade-ui-settings-clean.png`
- 聊天页与模型选择（对齐 DSH）：`docs/assets/ade-ui-chat-dsh.png`、`ade-ui-model-menu.png`、`ade-ui-chat-mobile.png`、`ade-ui-model-menu-mobile.png`
- 设置页 v3（对齐 DSH：服务商行 → 单卡编辑器，API Key 主字段 / 模型列表 / 自定义设置折叠）：`docs/assets/ade-ui-settings-providers.png`、`ade-ui-settings-provider-editor.png`、`ade-ui-settings-provider-advanced.png`、`ade-ui-settings-routing.png`、`ade-ui-settings-provider-added.png`
- 移动端（对话 / 会话抽屉 / 文件抽屉）：`docs/assets/ade-ui-mobile-chat.png`、`ade-ui-mobile-drawer.png`、`ade-ui-mobile-panel.png`

## 4. 证据命令

```bash
uv run pytest -q                       # 后端契约与端到端
uv run ruff check src plugins tests
uv run portico plugin check           # 10 个插件
cd web && npx tsc --noEmit && npx vitest run && npm run build
```

## 5. 已知限制（诚实清单）

- zgraph `zgraph-tool-exec` 已构建（v0.5.0，随包 macOS arm64 二进制），文件工具与 jail 已用真实二进制验证；bash 的 Seatbelt 需要在**非沙箱宿主**上启动网关验证（嵌套 Seatbelt 下 bash 不可用，helper 会明确报 `sandbox_unavailable`）。
- 发布前检查不再由网关内置：项目根 `AGENTS.md` 写清 pytest/ruff/tsc/vitest/build 清单，agent 自己执行；网关只暴露 `git_merge` / `git_push_main` / `git_tag` 三个分步工具，旧的 `POST /sessions/{id}/ship` 作为人工/脚本兼容接口保留。
- 分步流程是 `git_merge`（本地 `merge --no-ff`）→ `git_push_main`（push origin main）→ `git_tag`（打下一个 patch tag 并推送）。内核改动需要重启进程，前端改动需要重新构建。分支推送仍由 `git_push` 工具负责（不允许直接推 main）。
- 技能目录每次请求重新扫描（没有文件监听/热更新）；技能正文截断到 32 KiB。
- 移动端审批仍是卡片内嵌，不是设计稿的底部抽屉；真机 Safari 未手测。
- 请求级覆盖面板已于 2026-12-15 从界面上移除（见 §14）；网关侧的 `overrides` 协议仍在，前端不再设置。
- agent 段的 `command_timeout_s` / `max_output_chars` 目前不在设置页编辑；修改仍需 YAML 或重启。

## 11. Linux 沙箱与 Docker（2026-12-10）

设置页「沙箱与 agent」新增 Linux 沙箱模式（自动 / 强制 bwrap / 不套沙箱）：`docs/assets/ade-ui-settings-sandbox-linux.png`。

在 `ali_hy`（Ubuntu 22.04，Docker 29.9.3，bubblewrap 0.6.1）验证：

```bash
# 宿主机 bwrap 语义
bwrap --die-with-parent --unshare-all --ro-bind / / --tmpfs /tmp \
  --bind /tmp/ade-ws /tmp/ade-ws --proc /proc --dev /dev --chdir /tmp/ade-ws -- \
  bash --noprofile --norc -c 'touch ok.txt && echo RW_OK; touch /etc/nope || echo RO_OK; curl -m 3 https://example.com || echo NO_NET'
# → RW_OK / RO_OK / NO_NET

> 2026-12-13 起沙箱网络由 `agent.sandbox_network` 控制（默认放开，对齐 DSH）。
> 上面的 `NO_NET` 现在对应显式设置 `sandbox_network: false`；默认配置下同一命令输出 `NET_OK`。

# 镜像构建与启动
docker compose up -d --build
curl -fsS http://127.0.0.1:8787/api/v1/health

# 容器内工具提供者真实走 bwrap
docker compose exec -T zportico python - <<'PY'
import asyncio
from plugins.tools_code.portico_tools_code import CodeTools, Config

async def main():
    tools = CodeTools(Config(bash_sandbox="bwrap"), allow_bash=True)
    result = await tools.execute(
        "bash",
        {"command": "touch ok && (touch /etc/x || echo RO_OK) && (curl -m 2 -sS https://example.com || echo NO_NET)"},
        context={"workspace": "/workspaces"},
    )
    print(result.value)

asyncio.run(main())
PY
```

实测（2026-12-10，同上环境）：

- 健康检查 200，`/api/v1/health` 返回 10 个插件 active、0 failed；
- 工具提供者输出 `RW_OK / RO_OK / NO_NET`，`meta.sandbox == "bwrap"`，
  `/workspaces/tool-ok.txt` 在宿主卷落盘；
- `bwrap --version` → 0.8.0（镜像内）；
- 隐藏 `/usr/bin/bwrap` 后重启：启动日志出现「本次不提供 bash 工具」，
  直接调用报 `sandbox_unavailable`，恢复镜像后正常；
- `PUT /settings/agent` 200，写入 `/app/config/portico.yaml` 且生成 `.bak`。


## 12. 工作区模型与项目（2026-12-11）

- 普通对话：新建后 `workspace = <default>/sessions/<session_id>`，目录自动创建，`repo=null`；
- 项目：创建时 clone 仓库到指定工作区，项目内对话自动开 worktree；
- 界面截图：`docs/assets/ade-ui-projects.png`、`ade-ui-project-dialog.png`、
  `ade-ui-tools-hidden.png`、`ade-ui-settings-mobile-tabs.png`；
- 工具调用默认隐藏，待审批卡片保留；手机设置导航在顶部横向排列（5 个 tab，同一行）。


## 13. 轨迹分页（2026-12-11）

10 轮 / 1107 条事件的会话，修复前轨迹最多 5 页只显示 6 轮；修复后完整显示 10 轮。
截图：`docs/assets/ade-ui-trajectory-10.png`。

## 14. 输入条精简：工具开关与请求覆盖（2026-12-15）

- 输入条底栏只剩：添加附件、模型（含思考强度）、上下文环、工具审批模式、发送/停止；
  「工具 开/关」与「请求覆盖」两个入口都不在了。
- 工具**恒开**：每轮 `POST /api/v1/chat/stream` 的请求体都带 `tools`（网关已注册的工具表）。
- 覆盖面板与它的草稿/校验/本地存取模块一并删除；网关侧的 `overrides` 协议未动，前端不再设置。
- 判据：`web/e2e/composer-trim.spec.ts`（底栏无两个入口、请求恒带工具表），
  全量 `npx playwright test` 44 例通过。

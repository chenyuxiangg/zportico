# 工作令牌配置界面优化方案（v2）

> 界面稿：`docs/design/work-token-ui-v2.svg`（1600×2880，浏览器直接打开即可）
> 现状代码：`web/src/features/settings/WorkTokenSettings.tsx`、`plugins/auth_worktoken/authz_grants.py`
> 状态：**已实现**。表单层 `workTokenDraft.ts`（纯函数 + 21 条单测）、`WorkTokenForm.tsx`（六段式）、`WorkTokenCredentialDialog.tsx`（添加凭证）、`WorkTokenSettings.tsx`（列表 + 预览 + 保存）；后端补了 `options.tools` / `options.credentials` 与 `grantable_secrets` 通配。下面「问题」一节记录的是改造前的现状。

## 问题

| 现状 | 问题 |
| --- | --- |
| `grants` 是一整个 JSON `textarea`（`WorkTokenSettings.tsx:373`） | 用户要手写 `tools.allow` / `fs[].mode` / `repos[].credential_secret`，错一个字段就是 400 |
| 三个「模板」只是把 JSON 串塞进输入框 | 模板改不了细节，改完又回到手写 JSON |
| 凭证要先在 `secrets.yaml` 手写值 + 在部署配置 `authz.grantable_secrets` 里加名字 | 创建令牌时无法「顺手添加 GitHub PAT / SSH key」，普通用户根本走不通 |
| 目录只能手打绝对路径 | `allowed_roots` 里的合法路径不可见，只能猜 |
| GitHub / GitLab / 通用 API 密钥混在 `secrets: []` 里 | 没有「平台」概念，用户不知道这把密钥能干什么 |

## 方案要点

1. **表单即配置，JSON 退成只读镜像。** 左侧六段式表单（基本信息 → 代码托管与凭证 → 工具 → 目录 → 仓库与分支 → 网络），右侧实时渲染「生效预览」与部署上限检查；JSON 只在「高级」里展开成**只读**镜像（`JSON.stringify(formToGrants(form))`），要改就回表单——单向同步没有「两边不一致该信谁」的问题。
2. **凭证按平台添加入口。** 「添加凭证」按钮打开弹窗：平台（GitHub / GitLab / 通用 API 密钥）+ 认证方式（GitHub：PAT / SSH 私钥），名字跟着平台自动给前缀（`github_pat_*` / `github_ssh_*`），值写 `secrets.yaml`（0600）后立刻清空组件 state、永不回显；保存后自动把名字并进当前令牌的 `secrets[]`，仓库行下拉里也随即可选。名字不在部署白名单时弹窗直接说明「会保存但引用会被拒」。
3. **工具点选，按组分组。** 文件与检索 / 命令与任务 / Git / 网络与技能四组 chip；高风险组标题带 `⚠ 高风险` 提示，`ask_user` 标为常开、不可取消（后端 `_ALWAYS_ALLOWED_TOOLS` 已经是这个语义）。
4. **目录选择器。** 列出 `options.grantable_roots`，每行一个「只读 / 读写」分段控件；`$workspace` / `$project` 作为会话/项目根单独置顶。
5. **仓库行 + 分支模式 + 凭据下拉。** remote 输入会自动归一成 `host/owner/repo`（后端 `normalize_remote` 已支持 SSH/HTTPS 两种写法），actions 用「读 / 推送」两个胶囊，分支模式支持通配。
6. **校验前置到界面。** 右侧预览实时跑「部署上限」检查（目录在 `allowed_roots` 内、凭证在 `grantable_secrets` 内、host 在 `allowed_repo_hosts` 内），把现在的保存期 400 变成编辑期的黄条提示。
7. **保存后仍默认禁用**（沿用后端 `enabled=False` 的安全默认），提示用户核对预览再在列表里启用。

## 界面字段 → `grants` 映射

| 界面 | grants |
| --- | --- |
| 名称 / 描述 / 有效期 | 令牌元数据（`name` / `description` / `expires_at`） |
| 认证方式 + 凭证名 | `repos[].credential_secret`；值在 `secrets.yaml`，不进 `grants_json` |
| 工具勾选 | `tools.allow`（未勾选的不写入）/ `tools.deny` |
| 目录 + 只读/读写 | `fs[].root` / `fs[].mode` |
| 仓库 + 动作 + 分支 | `repos[].remote` / `actions` / `branches` |
| 网络 | `network.mode` / `network.hosts` |
| 高级区 | `limits` / `secrets` / `skills` |

## 后端：已补 / 未补

已按方案落地（本轮实现）：

1. `GET /api/v1/work-tokens/options` 增补 `tools: string[]` 与 `credentials: [{name, pattern, platform, kind, configured}]`。
   - `tools` 来自真实工具表（`tool_runtime.list_tools`），界面据此分组；工具运行时没起来时返回 `[]`，前端退回内置分组，编辑器不会因此打不开。
   - `credentials` 由 `grantable_secrets` + `secrets.yaml` 里已有的名字合成；只给名字、平台、类型、`configured`，**值永不出口**（`ScopedSecrets.names()` 只列命中本插件 `secrets = ["*"]` 声明的名字）。
   - 通配项（`github_pat_*`）只列已存在的密钥；精确项即使没填值也列出来，用户才知道「槽位存在但还空着」。
2. `authz.grantable_secrets` 支持通配（`github_pat_*`）：保存校验（`normalize_grants`）、运行期检查（`check_secret`）统一走 `secret_grantable()`，前端 `secretAllowed()` 用同一套语义，不会出现界面说越界而服务端放行。
3. 凭证写入仍复用现成的 `PUT /settings/secrets/{name}`（写 `data/secrets.yaml`，0600，值不回显）。「添加凭证」弹窗按平台/认证方式生成名字前缀，保存后顺手把名字并进当前令牌的 `secrets[]`。

以下三项在 v3 已补齐（见 `docs/design/work-token-credentials-v3.md`），保留原文记录当时的边界：

1. `POST /api/v1/settings/credentials/{name}/verify`：只读探测（GitHub `GET /user` + 目标仓库 `GET /repos/{owner}/{repo}`），回 `{ok, can_read, can_push, checked_at}`。界面留了位置但还没有「测试」按钮。
2. `options.roots: [{path, writable, label}]`：目录选择器现在只有 `grantable_roots: string[]` 的字符串列表，没有「可写 / 只读」的部署建议，读写档位由用户在令牌里选。
3. 部署侧「令牌创建时自动追加白名单」：受管部署仍需运维先把 `github_pat_*` 这类前缀写进配置（安全边界不该由用户请求决定），但配好前缀后用户侧不再需要改部署配置。

## 实施顺序

1. ✅ 前端：`workTokenDraft.ts`（`grantsToForm` / `formToGrants` / `validateForm` / `groupTools` 纯函数 + 18 条单测），`WorkTokenForm.tsx` 六段式表单，`WorkTokenCredentialDialog.tsx` 添加凭证弹窗，`WorkTokenSettings.tsx` 右侧预览与保存。
2. ✅ 后端：`options.tools` / `options.credentials` / `grantable_secrets` 通配。
3. ⬜ 后端：`/settings/credentials/{name}/verify` 只读探测，前端再加「测试」按钮。
4. ⬜ 端到端：`web/e2e/work-tokens.spec.ts` 已按新表单改写（三条用例），本沙箱没有 Chromium，未能在本轮跑通，需要在有浏览器的环境跑一次 `npx playwright test work-tokens.spec.ts`。

## 设计约束（沿用 ade-ui 规范）

- 只有一个强调色 `#4176e6`；主按钮黑底白字；状态色只出现在状态文字上。
- 字号四档 11（辅助）/12–13（辅助与正文）/14（小标题）/15–20（标题）；卡片圆角 12、控件 8、胶囊 999。
- 触控目标 ≥44px（手机视图的保存按钮 44 高）；输入控件在手机上字号 ≥16px。
- 手机视图把六段折叠成「分段卡片 + 底部固定摘要条」，避免长表单滚动丢失保存按钮。

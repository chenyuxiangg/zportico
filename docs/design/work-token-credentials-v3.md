# 工作令牌：凭证登记、只读探测与目录声明（v3）

> 承接 `docs/design/work-token-ui-v2.md`。v2 把 grants 从 JSON 换成表单，但仍有三处
> 「靠人再配一遍 / 到运行时才知道」的盲区。v3 把这三处的**事实来源**换掉：
> 凭证由界面登记即可被引用、凭证可用性可以只读探测、目录读写档位有部署声明。

## 问题与解法对照

| v2 遗留 | 根因 | v3 解法 |
| --- | --- | --- |
| 凭证必须先写 `secrets.yaml` + 部署加 `grantable_secrets` 前缀，否则引用 400 | 「可被引用」由全局名字白名单决定 | 界面登记表 `work_credentials`：登记过的凭证即可被令牌引用；`grantable_secrets` 降级为可选上限 |
| 凭证是否有效只能等一次真实推送 | 没有只读探测 | `POST /work-credentials/{name}/verify`：GitHub/GitLab PAT 只读探测 + SSH 密钥探测，结果落库 |
| 目录只有字符串列表，ro/rw 靠猜 | 没有可写建议与只读声明 | `options.roots: [{path, writable, readonly, label}]`；显式 `readonly_roots` 保存时硬拒 rw |

## 1. 凭证登记（`work_credentials`）

- 迁移 `plugins/auth_worktoken/migrations/002_work_credentials.sql`，与令牌同库；只存元数据
  （名字 / 平台 / 类型 / 显示名 / 上次验证结果），**值仍在 `secrets.yaml`（0600）**。
- 接口：
  - `GET /api/v1/work-credentials`：登记过的 + 部署白名单里已配置的（值永不出口）。
  - `POST /api/v1/work-credentials`：登记一把已写入 `secrets.yaml` 的凭证；名字必须已存在。
  - `DELETE /api/v1/work-credentials/{name}?delete_secret=true`：仍被任何令牌引用时返回 409。
  - `POST /api/v1/work-credentials/{name}/verify`：只读探测，结果写 `last_verified_*`。
- 登记边界：名字必须以界面生成的平台前缀开头（`github_pat_` / `github_ssh_` / `github_key_` /
  `gitlab_pat_` / `gitlab_ssh_` / `gitlab_key_` / `api_key_`）。部署密钥（`ZHIPUAI_API_KEY`
  这类）不匹配前缀，因此永远进不了登记表，也不会被令牌引用——这是「登记免白名单」的安全前提。
- 引用判定（保存期 `normalize_grants` 与运行期 `check_secret` 同一条）：
  `名字 ∈ 登记表 ∪ grantable_secrets（含通配）`。
- 前端「添加凭证」弹窗写入值后立即登记；设置页新增凭证列表（测试 / 删除 / 上次验证结论）。

## 2. 只读探测（`credential_verify.py`）

- GitHub PAT：`GET https://api.github.com/user`；给了 `remote` 再 `GET /repos/{o}/{r}`，
  用 `permissions.push` 推 `can_push`。GitLab PAT 同理（`/api/v4/user`、`/projects/{path}`）。
- SSH 私钥：临时目录写 0600 私钥，`ssh -T -o BatchMode=yes -o StrictHostKeyChecking=accept-new`
  （`known_hosts` 也用临时文件），解析 `successfully authenticated`。
- 安全约束：目标主机由平台固定，**不接受 URL**；仓库只接受 `host/owner/repo` 且 host 必须命中
  `allowed_repo_hosts`；禁重定向、禁用环境代理、10s 超时；返回值不含凭证值。
- 通用 API key 没有可用的只读探测接口，返回 `code=unsupported`（界面显示「未验证」而不是失败）。

## 3. 目录声明

- `options.roots` 由 `agent.allowed_roots` 派生（与 `grantable_roots` 同源），每项带：
  `writable`（`os.access` 建议值）、`readonly`（部署显式声明）、`label`（`root_labels`）。
- `writable` 只作建议：容器 / `bwrap` 的只读绑定与宿主权限口径可能不同。
- `readonly_roots` 里的目录：保存令牌时申请 `rw` 直接 400（`_check_readonly_roots`），
  前端把「读写」按钮置灰；`$workspace` / `$project` 不受影响。
- 前端目录胶囊与行内下拉都改用 `roots`，显示 label 与提示；不再只显示裸路径。

## 配置示例

```yaml
plugins:
  auth.worktoken:
    config:
      mode: bound
      # 可选上限：登记过的凭证不需要写这里；这里用于「运维托管、只允许固定几把」。
      grantable_secrets: ["github_pat_ci"]
      allowed_repo_hosts: ["github.com"]
      readonly_roots: ["/workspaces/zportico"]
      root_labels:
        /workspaces: "共享工作区"
```

## 迁移与兼容

- 旧令牌不需要迁移：`repos[].credential_secret` 语义不变，只是允许的名字集合扩大。
- 旧配置不需要改：`grantable_secrets` 仍然生效，作为上限。
- 已存在于 `secrets.yaml` 但没登记的凭证：在设置页「添加凭证」里替换一次值即可登记；
  或者部署继续用 `grantable_secrets` 放行。

## 测试

- `tests/plugins/auth_worktoken/test_authz_credentials.py`：登记后无白名单也能引用、未登记仍拒、
  验证结果落库与 404、被引用时删除 409、只读目录拒 rw 但允许 ro、`options.roots` 的 label/writable。
- `web/src/features/settings/workTokenDraft.test.ts`：登记凭证免白名单校验、显式只读目录报错。
- E2E `work-tokens.spec.ts`：表单建令牌 + 添加凭证 + 推送仓库（含登记）。
- 探测逻辑的网络/SSH 分支用模块级函数替换覆盖，不在单测里打真实外网。

## 未做（明确边界）

- 探测只回答「此刻这把凭证能否读到/推到**这个**仓库」；组织级限制、仓库归档、branch protection、
  SSH 主机指纹变化仍会在真实操作时失败。所以 `last_verified_at` 必须被当作「上次结论」而不是保证。
- `readonly_roots` 在两层生效：保存时拒绝对只读目录申请 rw，运行期文件工具写路径也被拒绝。
  但 bash 走的是 bwrap 挂载：若令牌对只读目录的**父目录**申请 rw，bash 仍能在父挂载里写进去。
  需要硬隔离时，把只读目录放在不被任何可写根覆盖的位置，或用 OS 权限兜底。
- 凭证仍不按用户隔离（`created_by` 已记录）；多用户需要再加 `user_id` 维度。
- 部署上限的编辑入口仍在 `portico.yaml` + 重启，未做设置页在线改写（改配置属于部署侧动作）。

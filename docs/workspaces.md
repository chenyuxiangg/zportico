# 工作区模型：普通对话与项目

## 普通对话

- 不绑定仓库，默认工作区是 `agent.default_workspace`（沙箱配置的根）；
- 每次新建会话自动创建 `<default_workspace>/sessions/<session_id>`，作为该会话的工具工作区；
- 工具、文件面板、worktree 面板都只看这个会话目录；没有 git 操作。

```
<default_workspace>/
└── sessions/
    ├── sess_xxx/      # 普通对话 A
    └── sess_yyy/      # 普通对话 B
```

## 项目

项目是一组共享同一工作区和代码仓的对话：

- 创建项目时指定 `name`、`workspace`（allowed root 下的子目录）与 `repo_url`；
- 服务端自动把仓库拉到工作区：空目录 `git clone`，已有仓库 `git fetch` + `git pull --ff-only`；
- 拉 GitHub 走 `agent.git_mirror` 配的镜像（见下），clone/fetch/pull 都改写到镜像，
  remote 里仍存 GitHub 原始地址，`git_push` 不受影响；
- 项目里的每个对话在项目仓库上自动开一个 worktree（`ade/<session_id>`），互相隔离；
- 项目列表按创建时间倒序，会话通过 `project_id` 归属项目。

```bash
POST /api/v1/projects
{"name": "Demo", "workspace": "/workspaces/demo", "repo_url": "git@github.com:you/demo.git"}

POST /api/v1/sessions
{"project_id": "proj_xxx"}   # 工作区/仓库由项目决定
```

约束：

- 项目工作区必须在 `agent.allowed_roots` 内，且不能是 allowed root 本身；
- 工作区路径在宿主与容器里必须**同名**（线上两边都是 `/workspaces`）：库里存的是绝对路径，
  对不上会导致宿主 `git worktree list` 判 worktree 为 `prunable`，见 [docker.md](docker.md#工作区路径必须与宿主一致)；
- 工作区已存在且非空时，必须是 git 仓库，否则 400；
- 公开仓库建议直接填 HTTPS 地址；填 `git@github.com:...` 时，SSH 克隆失败会自动再尝试 HTTPS（公开仓库可成功）；
- 大陆机房直连 GitHub 常见 30–50 KB/s（丢包把 TCP 窗口压死），32 MB 的仓库要十几分钟，
  会撞上克隆的 300s 超时（`git 操作超时（300s）`）。给 `agent.git_mirror` 配一个镜像前缀
  （如 `https://gh-proxy.com`，实测 2 MB/s）即可；镜像只对 `github.com` 生效，
  克隆成功后 `origin` 会被改回 `https://github.com/<owner>/<repo>.git`，推送仍走 GitHub。
  镜像失败（非超时）会自动回退直连；超时则直接报错，避免再等一个 300s；
- 私有仓库需要给容器挂载 deploy key（如 `-v ./ssh:/root/.ssh:ro`），或改用带凭据的 HTTPS 地址；
- 项目对话的 worktree 基线默认项目仓库 HEAD，可在创建会话时传 `base_ref`。

## 项目级沙箱权限

沙箱与审批的默认值在全局 `agent` 段（`bash_sandbox` / `sandbox_network` /
`approval_mode` / `auto_approve` / `secret_masks`）。项目可以在这之上**再收紧一层**，
入口是侧栏项目行右侧的盾牌按钮，接口：

```bash
GET  /api/v1/projects/{id}/agent   # 覆盖 + 全局继承值 + 最终生效值
PUT  /api/v1/projects/{id}/agent   # {"agent": {...}}；{} = 清除覆盖
```

- 只能覆盖那五个字段；`allowed_roots`、`default_workspace`、预算、worktree 根是
  部署级边界，项目改不了（400）；
- **默认只能更严**：bwrap、断网、审批改成 `always`、白名单收窄、遮蔽清单加长都可以；
  放宽（`none`、重新开网、审批改 `auto`）会被 400 拒绝，除非部署方在
  `agent.allow_project_relax: true` 里显式开门；
- 没设的字段继承全局，读取时现算：之后收紧全局会对所有项目立即生效，
  库里「已经比全局更松」的旧覆盖自动退化成继承；
- 生效范围是**这个项目下的所有会话**（含已有会话），下一轮工具调用即生效；
  子 Agent 与图节点的派生上下文（`sess_x/subagent/...`、`sess_x/node/...`）
  沿 `/` 回溯到父会话，用的是同一份边界——在受限项目里派子 Agent 不会变宽松；
  详情见 [docker.md](docker.md#按项目收紧沙箱)。
- 需要读工作区之外的共享目录（或往固定缓存写产物）时，用 `extra_read_roots` /
  `extra_write_roots` 按项目授权；路径必须落在部署方 `allowed_roots` 内、必须真实
  存在，且授权属于“放宽”，要部署方打开 `agent.allow_project_relax`。围栏规则
  （拒绝 `..`、敏感文件、符号链接逃逸）一条不减。

```yaml
# portico.yaml
agent:
  git_mirror: https://gh-proxy.com   # 留空 = 直连 GitHub
```

## 界面

- 侧栏分「项目」与「对话」：项目可展开/收起，`+` 在项目内新建对话；
- 右上角 `+` 新建项目，弹窗填名称、工作区、代码仓；创建成功后自动 clone 并打开第一个对话；
- 普通对话使用「新建会话」；
- 对话界面默认不展示工具调用卡片，只在工具等待确认时显示审批卡片；
- 每轮正文后面挂「本轮产出」卡片：数据是**整会话按轮聚合**的（`GET
  /api/v1/sessions/{id}/turn-files`），所以只加载最新一页时更早轮次的产出也还在。
  口径是成功的 `write` / `edit` / `present` 结果，加上 `bash` 结果里的工作区快照
  （`changed_files` / `created_files`，脚本生成的产物不经写工具）；`deleted_files`
  与敏感路径不列。
- 卡片收哪些后缀由部署方配置，默认文档类九种：

```yaml
agent:
  deliverable_extensions: [.html, .docx, .doc, .ppt, .pptx, .md, .xlsx, .xls, .svg]
```

  留空 = 不按后缀过滤。设置页「沙箱与 agent」里可以逐行编辑（写 `md` 或 `.md`
  都行，服务端补前导点并去重）；通配符（`*.md`）与路径分隔符会被 400 拒绝。

## 重置上下文（`/reset`）

长会话的上下文会被反复压缩和退化（复读、只回计划）污染到无法恢复；过去只能新建
会话，而新会话会开一个新 worktree，正在改的文件就丢了。

对话里发 `/reset`（或 `/reset-context`）即可**只换上下文、保留现场**：

- 后端 `POST /api/v1/sessions/{id}/context/reset` 只把 `compacted_through_seq`
  推到最新一条消息，再写一句「上下文已由用户重置」的 checkpoint；
- 消息、事件、工作区文件、git 分支、worktree **一个字节都不删**——界面上历史还在，
  模型却从零开始，需要什么就重新读文件；
- 审计事件 `context.reset` 落在 `session_events`（带 `through_seq` 与条数）；
- 有轮次正在跑时返回 409；会话还没有任何消息时返回 400；重复重置是幂等的。

界线：它不清理 todo / goal，也不删历史；要连历史一起清，仍然只能删会话。

## 每周自动归档

会话列表按**最后对话时间**（`updated_at`）倒序；每周日 23:00（北京时间
`Asia/Shanghai`）系统把还没归档的会话按「最后对话所在的 ISO 周」归档成
**周（第一层）→ 项目（第二层）→ 会话（第三层）**：

```bash
GET /api/v1/session-folders          # 只读：两层目录一次给全，前端自己拼树
GET /api/v1/session-folders?level=week        # 只要周目录（第一层）
GET /api/v1/session-folders?parent_id=fold_x  # 只要这一周下的项目目录（第二层）
GET /api/v1/sessions?archived=true   # 归档会话（活跃列表 GET /sessions 默认不含它们）
GET /api/v1/sessions?folder_id=fold_xxx
```

- 目录**只能由系统创建**：用户既没有 API 也没有界面入口。两层各自幂等：同一周只有
  一个周目录（`key` = `2026-W10`），同一周里同一项目只有一个子目录
  （`(parent_id, scope)` 唯一，均为部分唯一索引），归档重跑、停机补跑都不会造出重复目录。
- 第一层是周目录（`parent_id` 为空，名字如「2026 年第 10 周」，`session_count` 只数
  直接挂在上面的会话，通常是 0）；第二层是项目目录（`parent_id` = 周目录 id，
  `scope` = 项目 id，名字是项目名；无项目的普通对话进 `scope = ''` 的「普通对话」）。
- 会话只挂在**第二层**：`sessions.folder_id` 指向项目目录，所以点开某周能看到这一周
  有哪几个项目、每个项目几条对话。
- 归档**不是删除**：只写 `folder_id` + `archived_at`，会话内容、worktree、项目归属都不变。
- 用户重新对话（新的用户消息落库后）会话自动移出归档，回到活跃列表；搬空的项目目录
  与因此变空的周目录会被自底向上清掉，不留空壳。正在生成的会话本轮跳过，下一次归档再处理。
- 017 → 018 的迁移会把旧的一层「周 × 项目」目录原地拆成「周父目录 + 项目子目录」，
  子目录沿用原来的 id，已归档会话的 `folder_id` 不变（不需要改数据就能直接打开）。
- 停机错过的那一次在启动时补跑（marker 存在 `auto_resume_meta` 的
  `session_archive.last_run`；首次启动无 marker 不补跑）。
- 可配（插件配置）：`archive_enabled`（默认 true）、`archive_weekday`（默认 6 = 周日）、
  `archive_hour`（默认 23）。


## Agent 提交与推送

agent 在沙箱里改代码，提交与推送都走宿主侧审批工具：`git_commit`（add + commit）和
`git_push`。这样 `.git` 不必进沙箱（worktree 的 gitdir 在只读挂载里），PAT 也不会
进入沙箱环境。沙箱本身的网络由 `agent.sandbox_network` 控制（默认放开，见
[docker.md](docker.md#沙箱网络与开发工具安装)）。

1. 部署端配置 GitHub token（不要写进聊天）：

```bash
# /opt/zportico/.env（0600）
PORTICO_GIT_TOKEN=github_pat_xxx
```

   fine-grained PAT 只需目标仓库的 `Contents: Read and write`。
2. `cd /opt/zportico && docker compose up -d` 让容器读取新环境变量。
3. 让 agent 在工作区/项目 worktree 里修改，先调用 `git_commit`（需要人工确认），再调用 `git_push`。
4. 工具需要人工审批；只允许推送当前分支（或显式 branch），`main`/`master` 会被拒绝。
5. token 只用于 host 侧 `git push` 的 HTTP header，不会传给模型、不会出现在沙箱环境或工具参数里；
   只允许发往 `github.com` 的 HTTPS remote。

工具失败时会返回 git stderr，便于判断是权限、分支还是网络问题。

### 发布：一键或分步

发布仍然全部在宿主侧执行，凭据与 `git_push` 同源（SSH origin 用宿主 `~/.ssh`，
HTTPS origin 用部署端 `PORTICO_GIT_TOKEN`）。agent 侧只提供三个分步工具：

- `git_merge`：合并 `--no-ff`，不推送、不打 tag；
- `git_push_main`：只接受已合并的会话分支，把 main 推到 origin；
- `git_tag`：只接受已推送的 main HEAD，打下一个 `vX.Y.Z` tag 并推送。

三个工具都单独审批，都不会跑发布前检查，也不会 bump `version.py`；pytest/ruff/构建与
版本号仍按项目根 `AGENTS.md` 的约定由 agent 先做。旧的 `POST /sessions/{id}/ship`
保留为人工/脚本的一键兼容接口。

升级到拆分版本时，数据库迁移 `003_default_release_tools` 会把这三个工具补进名为
`default` 的令牌，并从它的 `tools.allow` 里移除已删除的 `ship`；其它令牌不受影响。


## 同步项目代码（服务端）

沙箱只把 worktree 工作目录绑成可写，父仓的 `.git` 在只读挂载里，因此 agent 在沙箱里
执行 `git fetch`/`git pull`/`git commit` 仍会失败。这是文件边界，不建议把 `.git`
整体塞进沙箱；提交与同步都走宿主侧工具。

同步由宿主机侧完成：

- 侧栏项目行右侧的刷新按钮（`POST /api/v1/projects/{id}/sync`）
- 服务端在项目主仓执行 `git fetch --all --prune` + `git pull --ff-only`
- 主仓有未提交改动或没有 upstream 时返回 git 错误
- **已有会话的 worktree 不会自动更新**（避免覆盖会话中的改动）；同步后新建会话会使用新 HEAD

这样不需要把 `.git` 改成可写；容器仍然需要出网（LLM、clone、push），沙箱是否出网
由 `agent.sandbox_network` 单独控制。


### 让 agent 同步当前会话

项目会话里 agent 可以调用审批工具 `git_sync`：

1. 宿主机执行 `git fetch --prune origin`
2. 找到远端默认分支（如 `origin/main`）
3. 合并进当前 worktree 分支（`ade/<session>`），不使用 force
4. 工作区有未提交改动时拒绝；冲突时自动 `git merge --abort` 并返回错误

这同步的是**当前会话的 worktree**，不需要新建会话；工具需要人工确认。
项目主仓的更新（供新会话使用）仍然是侧栏项目行的刷新按钮。

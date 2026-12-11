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
- 工作区已存在且非空时，必须是 git 仓库，否则 400；
- 公开仓库建议直接填 HTTPS 地址；填 `git@github.com:...` 时，若容器没有 SSH 私钥会自动回退 HTTPS（公开仓库可成功）；
- 私有仓库需要给容器挂载 deploy key（如 `-v ./ssh:/root/.ssh:ro`），或改用带凭据的 HTTPS 地址；
- 项目对话的 worktree 基线默认项目仓库 HEAD，可在创建会话时传 `base_ref`。

## 界面

- 侧栏分「项目」与「对话」：项目可展开/收起，`+` 在项目内新建对话；
- 右上角 `+` 新建项目，弹窗填名称、工作区、代码仓；创建成功后自动 clone 并打开第一个对话；
- 普通对话使用「新建会话」；
- 对话界面默认不展示工具调用卡片，只在工具等待确认时显示审批卡片。

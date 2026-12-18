# MCP 与技能：界面配置 / 上传

设置页（侧栏「设置」）里新增了 **MCP** 分区，并为 **技能** 分区加了上传与删除。
两者都只写本机数据，不碰 `portico.yaml`。

## MCP

### 数据落在哪

`<data_dir>/mcp_servers.json`（默认 `~/.portico/mcp_servers.json`，data_dir 由 `portico.yaml` 决定）。
设置页顶部的路径就是当前生效的注册表文件；用 `plugins.mcp.runtime.config.registry_path`
可以指到别处。

格式与图节点 `mcp` 配置共用一套 server 名规则（`^[a-z0-9][a-z0-9_-]{0,63}$`，最多 16 个）：

```json
{
  "jira": {
    "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-everything"],
    "env": { "TOKEN": "..." },
    "timeout_ms": 30000,
    "tools": [
      { "name": "search", "description": "搜索", "parameters": { "type": "object" } }
    ]
  }
}
```

### 界面能做什么

- **新增 / 编辑**：server 名、启动命令（stdio）、参数（每行一个）、环境变量（`KEY=value` 每行一个）、单次调用超时。
  保存后立即写盘并重载 `mcp.runtime`，工具以 `mcp__<server>__<tool>` 出现在工具表里，不需要重启网关。
- **拉取工具**：连上 server 做 `initialize` 握手后跑 `tools/list`，把它真正声明的工具（含 JSON Schema）
  写回注册表。手工抄 schema 容易错，推荐一律用这个按钮。
- **删除**：从注册表移除并重载，工具随即从工具表消失。
- **密钥不回显**：列表接口里 `env` 的值一律是 `***`；提交时值写 `***` 表示「沿用已保存的值」，
  所以编辑一个 server 不会把已有密钥清空。

改名等于「新建一个 + 删掉旧的」：工具前缀跟着 server 名走，改名后原来名字下的工具就没了。

### 能力边界

- 只支持 stdio server（有 `command`）。注册表里只填 `url` 的 server 在调用时会报
  `mcp_unsupported：仅支持 stdio server（command）`。
- 每次 `tools/call` 起一个子进程并做一次握手，超时按 `timeout_ms` kill。长驻会话/HTTP/SSE 传输还没做。
- 工具白名单仍在图节点侧：`mcp: { servers: [...], allow: ["mcp__jira__*"] }`；
  主对话里的 MCP 工具按 `agent.approval_mode` + `agent.auto_approve` 走审批。

## 技能上传

### 放哪

`plugins.skills.config.user_dir`，默认 `~/.ade/skills`；设置页技能分区底部会显示实际路径。
发现优先级不变：工作区 `.ade/skills` > 用户目录 > `agent.skills_dirs` > 自带。

### 接受什么

- **单个 `SKILL.md`**：文件名必须是 `SKILL.md`，目录名取 frontmatter 里的 `name`。
- **`.zip`**：可以是 `<name>/SKILL.md`（可以带 `references/` 之类的同级文件），
  一个 zip 里有多个 `<name>/SKILL.md` 就一次装多个；根目录放 `SKILL.md` 也认。

校验规则与手工放目录完全一致（`parse_skill`）：`name` 必须 kebab-case 且与目录名相同、
`description` 必填且 ≤1024 字。任何一条不满足就整批不落盘——先写临时目录、全部通过才换名，
不会留下半个技能。

### 限制

- 上传本体 ≤5 MB，解压后 ≤20 MB，单个技能 ≤200 个文件，zip 条目 ≤2000（挡 zip 炸弹）。
- zip 里的绝对路径、`..`、盘符条目直接丢弃；落盘前再校验一次路径仍在目标目录内。
- 同名技能默认拒绝，勾选「覆盖同名」后重试。
- 只有用户目录里的技能能删；工作区与自带技能是只读资产（列表里 `removable: false`）。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/settings/mcp` | 注册表（env 只有 `***`）+ `registry_path` + `tool_count` |
| PUT | `/api/v1/settings/mcp/{name}` | 新增/修改，body `{"server": {...}}`，写盘后重载插件 |
| DELETE | `/api/v1/settings/mcp/{name}` | 删除并重载 |
| POST | `/api/v1/settings/mcp/{name}/discover` | `initialize` + `tools/list`，`?save=false` 只读不写 |
| POST | `/api/v1/skills` | 上传安装，裸流 + `X-Portico-Filename`，`?overwrite=true` 覆盖 |
| DELETE | `/api/v1/skills/{name}` | 删除用户目录里的技能 |

写接口都要求本机来源（loopback Host 且 Origin 与之一致，或者已登录），与其它设置写接口一致；
上传走裸字节流，不引入 `python-multipart`。

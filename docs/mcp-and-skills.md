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
  "local": {
    "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-everything"],
    "env": { "TOKEN": "..." },
    "timeout_ms": 30000,
    "tools": [
      { "name": "search", "description": "搜索", "parameters": { "type": "object" } }
    ]
  },
  "remote": {
    "url": "https://mcp.example.com/mcp",
    "transport": "http",
    "headers": { "Authorization": "Bearer ..." },
    "timeout_ms": 30000,
    "tools": []
  }
}
```

### 界面能做什么

- **新增 / 编辑**：server 名、传输方式、以及该传输需要的字段（见下）、单次调用超时。
  保存后立即写盘并重载 `mcp.runtime`，工具以 `mcp__<server>__<tool>` 出现在工具表里，不需要重启网关。
- **拉取工具**：连上 server 做 `initialize` 握手后跑 `tools/list`，把它真正声明的工具（含 JSON Schema）
  写回注册表。手工抄 schema 容易错，推荐一律用这个按钮。
- **删除**：从注册表移除并重载，工具随即从工具表消失。
- **密钥不回显**：列表接口里 `env` 与 `headers` 的值一律是 `***`；提交时值写 `***` 表示
  「沿用已保存的值」，所以编辑一个 server 不会把已有密钥清空。

改名等于「新建一个 + 删掉旧的」：工具前缀跟着 server 名走，改名后原来名字下的工具就没了。

### 传输方式

MCP 的三种传输都支持，`transport` 决定走哪条：

| transport | 连什么 | 需要的字段 | 典型 server |
|---|---|---|---|
| `auto`（默认） | 按字段推断 | — | — |
| `stdio` | 本地子进程 | `command`（+ `args` / `env`） | `npx -y @modelcontextprotocol/server-everything` |
| `http` | Streamable HTTP（2025-03-26 起） | `url`（+ `headers`） | 托管服务，如 `https://mcp.example.com/mcp` |
| `sse` | 旧式 HTTP+SSE（2024-11-05） | `url`（+ `headers`） | 路径常以 `/sse` 结尾的旧实现 |

`auto` 的推断顺序：有 `command` 就是 `stdio`；只给 `url` 时，路径以 `/sse` 结尾按 `sse`，
其余按 `http`。推断结果不对就在界面上显式选一个——**显式选择永远优先**。

两者的区别只在传输层，报文和工具语义完全相同：

- **Streamable HTTP**：一条 URL 收发。POST 一条消息，响应可以直接是 JSON，也可以是一条 SSE 流
  （客户端必须同时接受，`Accept: application/json, text/event-stream`）。会话状态在
  `Mcp-Session-Id` 响应头里，客户端之后每个请求都要带上；协商到的版本回带在
  `MCP-Protocol-Version`。通知（如 `notifications/initialized`）回 202 且没有响应体。
- **旧式 HTTP+SSE**：GET 开一条长流，流上第一条 `endpoint` 事件给出 POST 地址，
  请求 POST 到那儿，**响应再从那一条 GET 流上回来**（POST 只回 202）。所以客户端必须先把
  GET 流读起来，否则请求发出去没人接响应。

两种传输都支持自定义请求头（`headers`，通常放 `Authorization`），值同样不回显、`***` 表示沿用。

### 能力边界

- 每次 `tools/call` 起一个新连接（stdio 是子进程、远程是一条 HTTP 请求）并重新握手，超时按
  `timeout_ms` 控制。**没有长驻会话**：好处是没有陈旧状态，代价是远程 server 每次多一次往返。
- 不实现 OAuth 授权流程：需要令牌的 server 请自己签好 token，填到 `headers` 里（`Bearer ...`）。
- 服务端通知（`notifications/*`）与 `resources` / `prompts` 能力暂不消费，只用到 `tools/*`。
- 工具白名单仍在图节点侧：`mcp: { servers: [...], allow: ["mcp__jira__*"] }`；
  主对话里的 MCP 工具按 `agent.approval_mode` + `agent.auto_approve` 走审批。

### 原始字节上传：`upload_image_file`

有些 MCP server 除了 JSON 工具，还提供裸字节上传端点（rsim 的 `POST /images`）。
把这类文件塞进 `mcp__<server>__upload_image(b64)` 会让 base64 经过模型输出，
长载荷会提前停/多写/写错长度；`upload_image_file` 把这一段搬到 Portico：

```json
{
  "path": "output/image/osz.elf",
  "name": "osz.elf",
  "board": "qemu-virt"
}
```

- `path` 必须是**会话工作区内**的文件，Portico 读原始字节；
- 用注册表里该 server 的 `url` 和 `headers`（含 `Authorization`）发 `POST /images`，
  token 不进沙箱、不进模型上下文；
- 第一次遇到 `E_MCP-02`（没有会话）会自动调该 server 的 `boot`，再重试一次；
- 默认 server 是 `riscv_sim`，默认端点是 `/images`；server 不存在或没有 `url`
  时这个工具不会注册。
- 文件上限默认 16 MiB（与 rsim 的 `MAX_UPLOAD` 对齐），只接受 `.elf` / `.bin`。

配置项（`plugins.mcp.runtime.config`）：

```yaml
image_upload_server: riscv_sim
image_upload_path: /images
image_upload_max_bytes: 16777216
image_upload_timeout_s: 120
```

工作令牌如果用了显式 `tools.allow` 白名单，需要把 `upload_image_file` 加进去；
空 allowlist 的令牌默认全放行。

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

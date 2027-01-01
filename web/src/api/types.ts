/**
 * 网关契约类型（与 api.v1 插件保持一致）。
 *
 * 这里手写而不是从 OpenAPI 生成：M0 阶段契约还在并行演进，
 * 手写类型能让人一眼看出前端依赖了哪些字段。
 */

/** 消息角色。 */
export type Role = 'user' | 'assistant' | 'system' | 'tool'

/** 消息内容片段。type 之外允许出现厂商私有字段。 */
export interface ContentPart {
  type: string
  text?: string
  [key: string]: unknown
}

/** Token 与成本。 */
export interface Usage {
  input_tokens: number
  output_tokens: number
  reasoning_tokens?: number
  cached_tokens?: number
  /** 没配价时为 null（界面显示「—」），不是 0。 */
  cost_usd?: number | null
  /** cost_usd 的币种（USD / CNY）；缺省按账单默认币种显示（¥）。 */
  cost_currency?: string
  /** provider = 厂商回报的用量；estimated = 厂商没回、本地粗估（费用也加 ≈）。 */
  source?: 'provider' | 'estimated'
}

/** 一条消息。 */
export interface Message {
  id: string
  session_id: string
  parent_id: string | null
  role: Role
  content: ContentPart[]
  usage: Usage | null
  status: string
  created_at: string
  /** 条目种类：message / function_call / function_call_output。 */
  item_type?: string
  /** 工具条目的附加信息（call_id / name / arguments / vendor）。 */
  meta?: Record<string, unknown>
  /** 这一条属于哪一轮（与事件流 turn_id 同源，用来按轮分组）。 */
  turn_id?: string | null
}

/** 一个会话。 */
export interface Session {
  id: string
  title: string
  model: string
  created_at: string
  updated_at: string
  message_count: number
  /** 会话工作区（worktree 路径或普通目录）。 */
  workspace?: string | null
  /** 绑定的仓库。 */
  repo?: string | null
  /** worktree 分支 ade/<session>。 */
  branch?: string | null
  base_ref?: string | null
  /** none / active / merged / degraded。 */
  worktree_status?: string
  /** 归属项目；普通对话为空。 */
  project_id?: string | null
  /** 归档目录（系统按周自动创建）；为空 = 活跃会话。 */
  folder_id?: string | null
  /** 归档时间（UTC ISO）；为空 = 活跃会话。用户重新对话后清空。 */
  archived_at?: string | null
}

/**
 * 归档目录：**只由系统创建**（每周日 23:00 北京时间自动归档），
 * 界面上没有新建/改名/删除入口。
 */
export interface SessionFolder {
  id: string
  /** 父目录：null = 周目录（第一层）；否则是某周下的项目目录（第二层）。 */
  parent_id: string | null
  /** 归属项目；'' = 不属于任何项目的普通对话（子目录显示为「普通对话」）。 */
  scope: string
  /** 周标识（`2026-W52`）：周目录全局唯一，项目目录在父目录内唯一。 */
  key: string
  /** 显示名：周目录 `2026 年第 52 周`，项目目录是项目名 / `普通对话`。 */
  label: string
  kind: string
  /** 这一周的开始（周一，北京时间日期），用于排序。 */
  period_start?: string | null
  created_at: string
  session_count: number
}

/** 项目：一组共享工作区/代码仓的对话。 */
export interface ProjectInstructions {
  project_id: string
  path: string
  exists: boolean
  text: string
}

export interface ProjectSyncResponse {
  project: Project
  head: string
}

export interface Project {
  id: string
  name: string
  workspace: string
  repo_url: string
  created_at: string
  updated_at: string
  session_count: number
  /** 项目级沙箱覆盖（只含项目自己设的字段）；空对象 = 完全继承全局 agent 段。 */
  agent?: ProjectSandboxOverrides
}

/** 项目能覆盖的沙箱字段：没设就是 `null`，表示继承全局。 */
export interface ProjectSandboxOverrides {
  /** Linux bash 沙箱模式；只能比全局更严。 */
  bash_sandbox?: 'auto' | 'bwrap' | 'none' | null
  /** 沙箱内 bash 是否允许出网；全局断网时不能单独放开。 */
  sandbox_network?: boolean | null
  /** 审批模式；只能比全局更严。 */
  approval_mode?: 'manual' | 'auto' | 'partition' | 'always' | null
  /** partition 模式的放行白名单；只能比全局更窄。 */
  auto_approve?: string[] | null
  /** 额外遮蔽的宿主路径；只能比全局更多。 */
  secret_masks?: string[] | null
  /** 工作区之外额外授权**只读**的目录；必须落在部署方 allowed_roots 内。 */
  extra_read_roots?: string[] | null
  /** 工作区之外额外授权**可写**的目录（隐含可读）；同样受 allowed_roots 约束。 */
  extra_write_roots?: string[] | null
}

/** 已解析的沙箱值（没有「继承」这一态，服务端算好了给界面显示）。 */
export interface ProjectSandboxResolved {
  bash_sandbox: 'auto' | 'bwrap' | 'none'
  sandbox_network: boolean
  approval_mode: 'manual' | 'auto' | 'partition' | 'always'
  auto_approve: string[]
  secret_masks: string[]
  extra_read_roots: string[]
  extra_write_roots: string[]
}

/** `GET/PUT /projects/{id}/agent` 的返回：覆盖 + 全局默认 + 最终生效值。 */
export interface ProjectSandboxPolicy {
  project_id: string
  overrides: ProjectSandboxOverrides
  inherited: ProjectSandboxResolved
  effective: ProjectSandboxResolved
  /** 部署方是否允许项目放宽全局边界（默认不允许）。 */
  allow_relax: boolean
  fields: string[]
}

/** 项目共享环境：GET /projects/{id}/env（docs/shared-env.md）。 */
export interface ProjectEnvStep {
  name: string
  ecosystem: string
  ready: boolean
  generation: string
}

export interface ProjectEnvStatus {
  enabled: boolean
  mode: string
  root: string
  exists?: boolean
  disk_bytes?: number
  quota_bytes?: number
  keep_generations?: number
  ecosystems?: string[]
  toolchains?: Record<string, string>
  bins?: Record<string, string>
  steps?: ProjectEnvStep[]
  warnings?: string[]
  issues?: string[]
  error?: string
}

export interface ProjectEnvRepairResult {
  ok: boolean
  step: string
  generation?: string
  duration_ms?: number
  output?: string
  error?: string
}

export interface ProjectsResponse {
  items: Project[]
}

/** 工作令牌的列表摘要（GET /work-tokens）。 */
export interface WorkTokenSummary {
  id: string
  name: string
  description: string
  enabled: boolean
  expires_at: string | null
  created_at: string
  updated_at: string
  version: number
  summary: {
    tools: number
    fs: number
    repos: number
    network: 'none' | 'allowlist' | 'any'
    secrets: number
    skills: number
  }
  bound: { projects: number; sessions: number }
}

export interface WorkTokenDetail extends WorkTokenSummary {
  grants: Record<string, unknown>
}

export interface WorkTokenListResponse {
  items: WorkTokenSummary[]
}

export interface WorkTokenCredentialOption {
  name: string
  /** 命中的白名单模式（精确名或通配前缀）。 */
  pattern: string
  platform: 'github' | 'gitlab' | 'generic' | string
  kind: 'pat' | 'ssh' | 'api_key' | string
  configured: boolean
  /** 是否是界面登记过的凭证（可直接被令牌引用）。 */
  registered: boolean
  /** 界面里的显示名（可空）。 */
  label: string
  /** 上次只读探测结果；null = 还没测过。 */
  last_verified_at: string | null
  last_verify_ok: boolean | null
  last_verify_detail: string
}

/** 目录选择器的一项：部署允许的根 + 是否可写建议。 */
export interface TokenRootOption {
  path: string
  writable: boolean
  /** 部署显式标记只读：保存 rw 会被服务端拒绝。 */
  readonly?: boolean
  label: string
  source?: string
}

/** `POST /work-credentials/{name}/verify` 的只读探测结果。 */
export interface WorkCredentialVerifyResult {
  name?: string
  ok: boolean
  code: string
  detail: string
  user: string | null
  can_read: boolean | null
  can_push: boolean | null
  remote: string | null
  checked_at: string
}

export interface WorkTokenOptions {
  grantable_roots: string[]
  grantable_secrets: string[]
  allowed_repo_hosts: string[]
  high_risk_tools: string[]
  mode: 'off' | 'bound' | 'enforced'
  /** 工具表里的名字（服务端给；为空时前端退回内置分组）。 */
  tools: string[]
  /** 凭证清单：名字 + 平台/类型 + 是否已填值（值永不出口）。 */
  credentials: WorkTokenCredentialOption[]
  /** 目录选择器：路径 + 可写建议 + 显示名。 */
  roots: TokenRootOption[]
}

export interface SessionWorkTokens {
  direct: WorkTokenSummary[]
  inherited: (WorkTokenSummary & { project_id?: string })[]
  effective: WorkTokenSummary[]
  inherit_project: boolean
  warnings: string[]
}

export interface ProjectWorkTokens {
  direct: WorkTokenSummary[]
  effective: WorkTokenSummary[]
  warnings: string[]
}

export interface AuthzDecision {
  allowed: boolean
  reason: string
  rule: string
  token_ids: string[]
  token_names: string[]
}

export interface SessionAccessPayload {
  mode: 'legacy' | 'bound' | 'enforced'
  session_id: string
  root_session_id: string
  tokens: WorkTokenSummary[]
  effective: {
    tools: string[]
    fs: Record<string, unknown>[]
    repos: Record<string, unknown>[]
    network: { mode: 'none' | 'allowlist' | 'any'; hosts: string[] }
    secrets: string[]
    skills: string[]
  }
  warnings: string[]
}

export interface AuthzAuditItem {
  id: number
  at: string
  session_id: string
  root_session_id: string
  request_id: string
  call_id: string
  resource_type: string
  resource: string
  action: string
  decision: 'allow' | 'deny'
  reason: string
  rule: string
  token_ids: string[]
}

export interface AuthzAuditResponse {
  items: AuthzAuditItem[]
}

export interface WorkspaceChild {
  name: string
  path: string
  is_repo: boolean
}

export interface WorkspaceRoot {
  path: string
  name: string
  exists: boolean
  children: WorkspaceChild[]
}

export interface WorkspacesResponse {
  items: WorkspaceRoot[]
  default: string | null
}

/** worktree 里变更的一个文件（GET /sessions/{id}/worktree）。 */
export interface WorktreeFile {
  path: string
  added: number
  removed: number
}

export interface WorktreeStatusResponse {
  session_id: string
  branch: string
  base_ref: string
  worktree: string
  status: string
  dirty: boolean
  commits_ahead: number
  /** 合并目标（主仓库当前分支）。 */
  target?: string
  files: WorktreeFile[]
}

/** Web 搜索/抓取配置（密钥只报是否已配置）。 */
export interface WebSettings {
  config: {
    search_provider: string
    searxng_url: string
    deepseek_base_url: string
    max_results: number
    max_queries: number
    timeout_s: number
    max_fetch_bytes: number
    max_fetch_chars: number
    max_redirects: number
    allow_private_hosts: boolean
  }
  effective_provider: string
  key_configured: Record<string, boolean>
  secret_names: Record<string, string>
}

/** 收件箱里排队的消息（对齐 DSH inbox）。 */
export interface InboxItem {
  id: string
  session_id: string
  target: 'next_turn' | 'next_step'
  text: string
  seq: number
  created_at: string
  /** queued：还在排队；claimed：已被某一轮领走、尚未落定（崩溃后可恢复）。 */
  state: 'queued' | 'claimed'
  claim_id?: string | null
}

/** 整会话的一个轮次（编号是全会话的 1-based 序号）。 */
export interface TurnIndexItem {
  turn_id: string
  index: number
  first_seq: number
  last_seq: number
  message_count: number
  status: string
  first_user_text: string
  created_at: string
}

export interface TurnIndexResponse {
  items: TurnIndexItem[]
}

/** 一轮产出的文件（`GET /sessions/{id}/turn-files`）。 */
export interface TurnFileItem {
  path: string
  name: string
  source: 'write' | 'edit' | 'present' | 'bash'
  presented: boolean
  added: number | null
  removed: number | null
}

export interface TurnFilesItem {
  turn_id: string
  files: TurnFileItem[]
}

export interface TurnFilesResponse {
  items: TurnFilesItem[]
  /** 实际生效的后缀白名单（空 = 不按后缀过滤）。 */
  extensions: string[]
}

/** 工作区目录里的一个条目。 */
export interface FileEntry {
  name: string
  path: string
  type: 'dir' | 'file'
  size: number | null
}

export interface FileListResponse {
  path: string
  entries: FileEntry[]
}

/** 每轮用量（GET /sessions/{id}/usage/turns）。 */
export interface TurnUsage {
  turn_id: string
  /** 这一轮所有上游调用的输入之和（账单口径）；不是上下文占用。 */
  input_tokens: number
  output_tokens: number
  reasoning_tokens: number
  cached_tokens: number
  /**
   * 最后一次上游调用的 prompt token = 这一刻真实的上下文占用。
   * 用 `input_tokens` 算百分比会因为工具循环里每次调用都重发整段历史而超过 100%。
   * null/undefined = 算不出来（多轮但轨迹缺失），此时不要显示百分比。
   */
  context_input_tokens?: number | null
  /** 没配价格时为空：界面显示「—」，不是 0。 */
  cost_usd: number | null
  /** cost_usd 的币种；缺省按账单默认币种显示（¥）。 */
  cost_currency?: string
  /** 这一轮里没配价的调用数：>0 时金额只是部分之和。 */
  unpriced_requests?: number
  steps: number
  created_at: string
}

export interface UsageTurnsResponse {
  items: TurnUsage[]
  totals: {
    input_tokens: number
    output_tokens: number
    reasoning_tokens: number
    cached_tokens: number
    cost_usd: number | null
    currency?: string
    /** 没配价、金额没算进去的调用数（>0 时界面要标明金额不完整）。 */
    unpriced_requests?: number
    turns: number
  }
}

export interface FileContentResponse {
  path: string
  content: string
  size: number
  truncated: boolean
}

/** 单文件 diff（GET /sessions/{id}/diff）。 */
export interface FileDiffResponse {
  path: string
  /** 基线：worktree 会话是 base_ref（可能是 commit SHA），普通仓库是 HEAD。 */
  base: string
  diff: string
  added: number
  removed: number
  untracked: boolean
  truncated: boolean
}

/** 会话 goal（GET /sessions/{id}/goal）。 */
export interface Goal {
  id: string
  revision: number
  objective: string
  phase: 'active' | 'paused' | 'complete' | 'blocked'
  rounds_started: number
  /** 0 = 不设固定轮次上限（由单轮预算 / 用户停止兜底）；正数为可选硬上限。 */
  max_rounds: number
  blocked_code?: string | null
  blocked_reason: string | null
  /** armed = 允许自动续行（进程本地状态，重载后需要人显式恢复）。 */
  continuation?: 'armed' | 'disarmed'
}

export interface GoalResponse {
  goal: Goal | null
  /** 续行是否已授权（进程本地）。 */
  armed: boolean
}

/** 会话任务树（GET /sessions/{id}/todos）。 */
export interface TodoItem {
  id: string
  content: string
  status: 'pending' | 'in_progress' | 'completed'
  parent_id: string | null
  weight: number
}

export interface TodosResponse {
  items: TodoItem[]
}

/** 会话运行状态（`GET /sessions/{id}/status`）。 */
export interface SessionStatusResponse {
  session_id: string
  running: boolean
  request_id: string | null
  /** 正在跑的这一轮的 generation_id；恢复时按轮重放。 */
  running_generation_id?: string | null
  /** 无人附着（页面挂起/断网）但仍继续生成。 */
  detached?: boolean
  /** 这一轮在同步流里的起点；重放从它前一条开始。 */
  running_turn_start_seq?: number | null
  /** 实时进度：轮次/工具数/写文件数（不落库，仅 running 时）。 */
  progress?: {
    round?: number
    tool_calls?: number
    written_files?: number
    created_files?: number
    /** 本回合上下文压缩次数（压缩抖动时增长很快）。 */
    compactions?: number
    elapsed_ms?: number
    input_tokens?: number
    output_tokens?: number
  } | null
  message_count?: number
  last_turn_id?: string | null
  latest_stream_seq?: number
}

/**
 * 一次轮询拿全当前会话状态（`GET /sessions/{id}/pulse`）。
 *
 * 以前前端开 6 条独立轮询（status / inbox / approvals / questions / goal /
 * todos），空闲时每分钟上百个请求。这里合并成一条，字段与各自端点同形。
 */
export interface ContextHealth {
  /** 连续退化两轮后标记：只提示人工重置/换模型，不自动清上下文。 */
  poisoned?: boolean
  poisoned_at?: string | null
  filler_degraded_streak?: number
}

export interface SessionPulseResponse {
  status: SessionStatusResponse
  approvals: ToolApproval[]
  questions: HumanInput[]
  goal: GoalResponse
  todos: TodoItem[]
  inbox: InboxItem[]
  context_health?: ContextHealth
}

/** 跨会话待处理项（`GET /pending`）：带会话标题，方便直接跳转。 */
export interface PendingItem<T> {
  item: T
  session_title: string
}

export interface PendingResponse {
  approvals: Array<ToolApproval & { session_title: string }>
  questions: Array<HumanInput & { session_title: string }>
}

/** 游标分页的一页。 */
export interface Page<T> {
  items: T[]
  next_cursor: string | null
}

/** 模型注册表里的一个部署。 */
export interface Deployment {
  provider: string
  model: string
  priority: number
  /** 部署声明的能力（含 context_window）；未声明时看目录或 models.yaml 的 context_windows。 */
  caps?: { context_window?: number | null; [key: string]: unknown } | null
  [key: string]: unknown
}

/** 设置页里的一条厂商配置（`portico.yaml` 的 `vendors` 段）。 */
export interface VendorSetting {
  provider: string
  name: string
  base_url: string
  models_url: string
  /** 只会是 `${secret:NAME}` 或空串；密钥本体不在这里。 */
  key: string
  extra_models: string[]
  note: string
  /** 快照里才有：引用的密钥是否已经填了值。 */
  key_configured?: boolean
}

/** 设置页里的一个部署（`models.yaml` 的别名条目）。 */
export interface DeploymentSetting {
  provider: string
  model: string
  priority: number
  tags?: string[]
  adapter?: string | null
  base_url?: string | null
  caps?: Record<string, unknown> | null
  enabled?: boolean
}

/** GET /api/v1/settings 的响应：脱敏后的配置快照。 */
export interface SettingsSnapshot {
  config_path: string
  models_path: string | null
  secrets_path: string
  vendors: VendorSetting[]
  models: Record<string, DeploymentSetting[]>
  routing: { default?: string | null; [key: string]: unknown }
  secrets: { name: string; configured: boolean }[]
}

/** GET /api/v1/skills 的一项。 */
export interface SkillInfo {
  name: string
  description: string
  source: string
  path: string
  enabled: boolean
  license: string
  /** 只有上传到用户目录的技能能删 / 覆盖。 */
  removable: boolean
}

export interface SkillListResponse {
  items: SkillInfo[]
  available: boolean
  /** 上传落盘目录（界面提示「装到哪了」）。 */
  upload_dir: string
}

/** POST /api/v1/skills 的结果。 */
export interface SkillInstallResponse {
  installed: string[]
  replaced: string[]
  dir: string
}

/** 一个 MCP server 声明的工具。 */
export interface McpToolInfo {
  name: string
  description: string
  parameters: Record<string, unknown>
  prompt: string
}

/** 传输方式：auto 由后端按 command/url 推断。 */
export type McpTransport = 'auto' | 'stdio' | 'http' | 'sse'

/** GET /api/v1/settings/mcp 的一项；env 与 headers 的值永远是占位符，密钥不回显。 */
export interface McpServerInfo {
  name: string
  /** stdio server 的启动命令。 */
  command: string
  args: string[]
  env: Record<string, string>
  /** 远程 server 的地址（http / sse 传输用）。 */
  url: string
  transport: McpTransport
  /** 远程 server 的附加请求头（通常放 Authorization），值不回显。 */
  headers: Record<string, string>
  timeout_ms: number
  tools: McpToolInfo[]
  tool_prompts: Record<string, string>
}

export interface McpListResponse {
  items: McpServerInfo[]
  available: boolean
  registry_path: string
  /** 注册表里的工具有几个真的进了工具表。 */
  tool_count: number
}

export interface McpWriteResponse {
  server: McpServerInfo
  write: { path?: string }
  applied: { reloaded: string[]; skipped: string[] }
}

export interface McpDiscoverResponse {
  name: string
  tools: McpToolInfo[]
  saved: boolean
}

/** 写入一个 server 时的请求体（env / headers 用 `***` 表示沿用已保存的值）。 */
export interface McpServerPayload {
  command?: string
  args: string[]
  env: Record<string, string>
  url?: string
  transport: McpTransport
  headers: Record<string, string>
  timeout_ms: number
  tools: McpToolInfo[]
  tool_prompts: Record<string, string>
}

/** GET /api/v1/settings/agent 的响应：agent 段只读视图。 */
export interface AgentSettingsResponse {
  allowed_roots: string[]
  default_workspace: string
  worktrees_root: string
  /** 拉取 GitHub 仓库时走的中转（镜像）前缀；空 = 直连 GitHub。 */
  git_mirror: string
  /** 单轮输入 token 预算；0 = 不限制。 */
  max_turn_input_tokens: number
  /** 单轮费用预算（币种由计量配置决定）；0 = 不限制。 */
  max_turn_cost: number
  /** 单轮模型轮次上限；0 = 不限制。到线按预算暂停（不是失败）。 */
  max_turn_rounds: number
  /** 掉线（页面挂起/断网）后的输入 token 预算；0 = 不额外限制。 */
  detached_max_turn_input_tokens: number
  /** 掉线后的费用预算；0 = 不额外限制。与全局预算取更严的那个。 */
  detached_max_turn_cost: number
  /** 模型只回计划就收尾时，本轮最多追加几次「继续，直接做」的催促；0 = 关闭。 */
  dangling_nudge_limit: number
  /** 催促用尽后仍只回计划时，用 pending todo 自动续行的 goal 轮次上限；0 = 不续。 */
  dangling_auto_continue_rounds: number
  /** 进程重启后的续跑策略。 */
  auto_resume: 'off' | 'ask' | 'resume'
  /** 只自动续跑最近这么多秒内开始的中断轮；0 = 不按时间过滤。 */
  auto_resume_max_age_s: number
  auto_resume_unsettled: 'off' | 'ask' | 'resume'
  auto_resume_settle_ms: number
  auto_resume_concurrency: number
  auto_resume_selection_limit: number
  command_timeout_s: number
  max_output_chars: number
  /** `subagent` 工具的默认模型（别名 / provider/model / 裸模型名）；空 = 跟随 routing.default。 */
  subagent_model: string
  allow_bash_sandbox: boolean
  bash_sandbox: 'auto' | 'bwrap' | 'none'
  sandbox_network: boolean
  zgraph_tool_bin: string
  skills_dirs: string[]
  graph_paths: string[]
  approval_mode: 'manual' | 'auto' | 'partition' | 'always'
  auto_approve: string[]
  /** 允许项目级覆盖放宽全局沙箱边界；默认 false（项目只能收紧）。 */
  allow_project_relax: boolean
  /** 「本轮产出」卡片收的后缀（小写带点）；空 = 不按后缀过滤。 */
  deliverable_extensions: string[]
}

/** GET/POST /api/v1/auto-resume：重启恢复卡。 */
export interface AutoResumeItem {
  session_id: string
  title: string
  status: 'awaiting-decision' | 'queued' | 'resuming' | 'resumed' | 'failed' | 'dismissed'
  error?: string | null
  error_code?: string | null
}

export interface AutoResumeRun {
  id: string
  started_at: string
  previous_settled: boolean
  closed_at?: string | null
  items: AutoResumeItem[]
}

export interface AutoResumeResponse {
  previous_run: { id: string; started_at: string; previous_settled: boolean } | null
  items: AutoResumeItem[]
  total: number
  selection_limit: number
  earlier_runs: AutoResumeRun[]
}

/** GET /api/v1/settings/raw 的响应：配置文件原文（已脱敏）。 */
export interface SettingsRaw {
  path: string
  exists: boolean
  text: string
  /** 被盖成 `***` 的疑似密钥处数。 */
  redacted: number
}

/** 写设置的结果：写了哪个文件、备份在哪、怎么生效的。 */
export interface SettingsWriteResponse {
  write: { path: string; backup: string | null; changed: boolean }
  applied: {
    vendors: number
    aliases: string[]
    reloaded: string[]
    skipped: string[]
  }
}

/** GET /api/v1/models 的响应。 */
export interface ModelsResponse {
  aliases: Record<string, Deployment[]>
  routing: { default?: string; [key: string]: unknown }
  default?: string
  /** models.yaml 顶层按型号配的上下文窗口（provider/model → tokens）。 */
  context_windows?: Record<string, number>
  /** models.yaml 顶层按型号配的能力覆盖（provider/model → 能力字段）。 */
  model_caps?: Record<string, Record<string, unknown>>
}

/** 插件信息（GET /api/v1/plugins、重载端点都返回这个形状）。 */
export interface PluginInfo {
  id: string
  name?: string
  version?: string
  state?: string
  error?: string | null
  provides?: string[]
  requires?: string[]
}

/** 模型目录里的一个型号。 */
export interface CatalogModel {
  id: string
  key: string
  category: string
  category_label: string
  /** true = 免费档，false = 收费，null = 未知 */
  free: boolean | null
  context_window: number | null
  /** 压缩压力窗口：真实窗口很大时的保守压缩阈值；null = 跟 context_window 一致。 */
  compaction_window?: number | null
  /** 退化点 D：实测开始退化的输入 token；null = 未标定。 */
  degradation_token?: number | null
  max_output_tokens: number | null
  capabilities: string[]
  /** 思考强度档位（低→高）；空 = 该型号不支持档位。 */
  reasoning_efforts?: string[]
  /** 厂商默认档位（只展示，不主动发）。 */
  default_reasoning_effort?: string | null
  /** 思考模式：always（强制思考）/ optional（可开可关）/ off（不支持）。 */
  thinking?: string | null
  /** 能力数据出处：vendor（厂商文档）/ probe（线上实测）/ litellm。 */
  capability_source?: string | null
  input_cost_per_token: number | null
  output_cost_per_token: number | null
  /** 来源：api = 厂商在售，static = 仅 LiteLLM 已知，extra = 手动补充 */
  sources: string[]
}

/** 模型目录里的一个厂商。 */
export interface CatalogVendor {
  provider: string
  name: string
  base_url: string
  available: boolean
  error: string | null
  note: string
  models: CatalogModel[]
}

/** GET /api/v1/catalog 的响应。 */
export interface CatalogResponse {
  vendors: CatalogVendor[]
}

/** 事件流里的一条记录（列表接口返回的是瘦身载荷）。 */
export interface SessionEvent {
  id: string
  session_id: string
  turn_id: string
  seq: number
  /** 会话级单调游标；老数据可能为 0。 */
  stream_seq: number
  type: string
  payload: Record<string, unknown>
  created_at: string
}

/** GET /api/v1/sessions/{id}/events 的响应。 */
export interface EventListResponse {
  items: SessionEvent[]
  next_cursor: string | null
}

/** GET /api/v1/sessions/{id}/turns/{turn_id} 的响应。 */
export interface TurnResponse {
  turn_id: string
  session_id: string
  events: SessionEvent[]
}

/** GET /api/v1/health 的响应。 */
/** GET /api/v1/auth/status 的响应。 */
export interface AuthStatus {
  enabled: boolean
  authenticated: boolean
}

export interface HealthResponse {
  status: string
  version?: string
  [key: string]: unknown
}

/** 统一错误体。 */
export interface ApiErrorBody {
  error: {
    code: string
    message: string
    request_id?: string
    /** 可选明细（例如 `client_outdated` 附带的 client_build / 协议版本）。 */
    details?: Record<string, unknown>
  }
}

/**
 * 请求里的消息片段。
 *
 * 正文是 `text`；附件只发引用（`vendor.attachment_id`），字节早已上传到
 * `POST /sessions/{id}/attachments`，网关发出前才现读现展开（对齐 DSH 的 attachment）。
 */
export interface ChatRequestContent {
  type: 'text' | 'image' | 'file'
  text?: string
  /** 附件引用：attachment_id + filename（其余元数据网关自己有）。 */
  vendor?: Record<string, unknown>
}

/** 请求里的条目。目前只有用户消息一种形态。 */
export interface ChatRequestItem {
  type: 'message'
  role: 'user'
  content: ChatRequestContent[]
}

/** 已上传的附件（对齐 DSH 的 attachment）。 */
export interface Attachment {
  id: string
  session_id: string
  filename: string
  mime_type: string
  /** image 走图片分段（需要 vision 部署）/ text 内联进 prompt / file 走 file 分段。 */
  kind: 'image' | 'text' | 'file'
  size: number
  sha256?: string
  created_at?: string
  /** 浏览器可直接用的地址（图片内联，其它按下载）。 */
  url?: string
}

/** GET /api/v1/sessions/{id}/attachments 的响应。 */
export interface AttachmentListResponse {
  items: Attachment[]
  /** 单个文件上限（字节）：界面在选文件时就拦一次。 */
  max_bytes: number
  max_inline_image_bytes: number
}

/** 网关已注册的工具。 */
export interface ToolSpec {
  name: string
  description: string
  parameters: Record<string, unknown>
  requires_approval: boolean
  provider: string
}

/** GET /api/v1/tools 的响应。 */
export interface ToolListResponse {
  items: ToolSpec[]
}

/** 审批决定。 */
export type ApprovalDecision = 'approve' | 'deny' | 'always'
/**
 * 恢复挂起调用时能带的决定。
 *
 * `answered` 只用于提问通道：答案已经由回答端点落库，这里只表示「可以继续」。
 * 审批那边永远只有 approve / deny / always 三个值——两套语义不混。
 */
export type ToolDecisionValue = ApprovalDecision | 'answered'

/** 一条工具审批记录。 */
export interface ToolApproval {
  call_id: string
  session_id: string
  request_id: string
  name: string
  arguments: Record<string, unknown>
  status: string
  decision: ApprovalDecision | null
  created_at: string
  decided_at: string | null
}

/** GET /api/v1/sessions/{id}/tool-approvals 的响应。 */
export interface ToolApprovalListResponse {
  items: ToolApproval[]
}

/**
 * 一条待用户回答的问题。
 *
 * 与 `ToolApproval` 是两条通道：审批问的是「准不准执行」（还能「本会话始终
 * 允许」），这里问的是「你选哪个 / 你说什么」——一次性输入，没有常驻授权。
 */
export interface HumanInput {
  input_id: string
  call_id: string
  session_id: string
  request_id: string
  name: string
  question: string
  /** 给用户点选的候选项；空表示只收自由文本。 */
  options: string[]
  status: string
  answer: string | null
  created_at: string
  decided_at: string | null
}

/** GET /api/v1/sessions/{id}/human-inputs 的响应。 */
export interface HumanInputListResponse {
  items: HumanInput[]
}

/** 请求级配置与凭证（`POST /chat/stream` 的 `overrides`）：只在这一轮生效。 */
export interface RequestOverrides {
  provider?: string
  model?: string
  base_url?: string
  /** 厂商 → `${secret:NAME}`；写明文会被网关拒绝。 */
  credentials?: Record<string, string>
  timeout_s?: number
  /** 透传给厂商的额外字段。 */
  vendor?: Record<string, unknown>
}

/** POST /api/v1/chat/stream 的请求体。 */
export interface ChatStreamRequest {
  session_id?: string
  model?: string
  /** 恢复挂起的工具调用时不带 items。 */
  items?: ChatRequestItem[]
  /**
   * 工具集由服务端按步骤捕获（DSH 的 ToolStep）：这里**不能**再传 tools，
   * 传了网关直接回 `client_outdated`（旧页面），界面提示刷新。
   */
  params?: Record<string, unknown>
  metadata?: Record<string, unknown>
  /** 页面构建号（`web/src/lib/version.ts`）；网关用它给出「页面过旧」的提示。 */
  client_build?: string
  /** 对话协议版本（`web/src/lib/protocol.ts`）；低于网关下限时回 `client_outdated`。 */
  client_protocol?: number
  /** 断线续传：重连时带上。 */
  resume?: boolean
  /** 断线续传：本次生成的服务端标识。 */
  generation_id?: string
  /**
   * 恢复挂起的工具调用：call_id → 决定。
   * 带上了就不再带 items，网关会跳过首轮模型调用，直接处理历史末尾的调用。
   */
  tool_decisions?: Record<string, ToolDecisionValue>
  /** 请求级配置与凭证；带上它网关会要求同源。 */
  overrides?: RequestOverrides
  /**
   * 重新生成 / 编辑重发：先把这最后一轮回溯掉（旧轮从消息与历史里消失），
   * 再用本次 items 写入新的用户消息。只能指向最后一轮，且会话必须空闲。
   */
  rewind_turn_id?: string
  /** 回溯原因（审计用）：重新生成 / 编辑重发。 */
  rewind_reason?: 'regenerate' | 'edit'
}

// ---------------------------------------------------------------------------
// 流式事件（设计文档附录 B）
// ---------------------------------------------------------------------------

export interface SessionStartedEvent {
  session_id: string
  message_id: string
  alias?: string
  provider?: string
  model?: string
  /** 断线续传用的生成标识（服务端可选返回）。 */
  generation_id?: string
}

export interface TextDeltaEvent {
  index: number
  text: string
}

/** DSH 风格无损 compact stream：dt[] 保留分片间隔，texts[]/args[] 保留原文。 */
export type AssistantStreamRecord =
  | {
      type: 'text-chunks' | 'reasoning-chunks'
      time0: number
      index: number
      dt: number[]
      texts: string[]
    }
  | {
      type: 'tool-call-chunks'
      time0: number
      index: number
      dt: number[]
      id: string
      name?: string
      args: string[]
    }

export interface AssistantStreamEvent {
  request_id?: string
  start_seq?: number
  records: AssistantStreamRecord[]
}

export interface ToolCallDeltaEvent {
  call_id: string
  name: string
  arguments: string
}

export interface ToolCallDoneEvent {
  call_id: string
  name: string
  arguments: unknown
  requires_approval: boolean
}

/** 工具失败的结构化错误 `{ name, code, reason? }`（判据 11）。 */
export interface ToolFailure {
  name: string
  code: string
  reason?: string
}

export interface ToolResultEvent {
  call_id: string
  name?: string
  output: unknown
  status: string
  /** 展示元数据（path / diff / exit_code / duration_ms），只给界面。 */
  meta?: Record<string, unknown>
  /** 失败时的结构化错误；界面按 code 判别，不解析错误文本。 */
  error?: ToolFailure | null
}

/** 工具开始执行（宿主工具或沙箱工具）。 */
export interface ToolStartEvent {
  call_id: string
  name: string
  arguments?: unknown
  status?: string
}

/** 工具调用在等人工确认。 */
export interface ToolApprovalRequiredEvent {
  call_id: string
  name: string
  arguments: Record<string, unknown>
  status: string
  reason: string
}

/** 提问通道的事件：等一个答案，不是等一个许可。 */
export interface ToolHumanInputRequiredEvent {
  call_id: string
  name: string
  arguments: Record<string, unknown>
  status: string
  reason: string
  meta: {
    input_id: string
    question: string
    options: string[]
  }
}

export interface CitationEvent {
  doc_id: string
  title: string
  heading?: string
  score?: number
}

export interface UsageEvent {
  input_tokens: number
  output_tokens: number
  reasoning_tokens?: number
  cached_tokens?: number
  cost_usd?: number
  cost_currency?: string
}

export interface ErrorEvent {
  code: string
  message: string
  retryable: boolean
}

export interface DoneEvent {
  finish_reason: string
  message_id: string
}

export interface MemoryUpdatedEvent {
  ids: string[]
  action: string
}

/** 解码后的事件，按 type 区分。 */
export type StreamEvent =
  | { type: 'session.started'; data: SessionStartedEvent }
  | { type: 'assistant.stream'; data: AssistantStreamEvent }
  | { type: 'text.delta'; data: TextDeltaEvent }
  | { type: 'text.done'; data: TextDeltaEvent }
  | { type: 'reasoning.delta'; data: TextDeltaEvent }
  | { type: 'tool_call.delta'; data: ToolCallDeltaEvent }
  | { type: 'tool_call.done'; data: ToolCallDoneEvent }
  | { type: 'tool.approval_required'; data: ToolApprovalRequiredEvent }
  | { type: 'tool.human_input_required'; data: ToolHumanInputRequiredEvent }
  | { type: 'tool.start'; data: ToolStartEvent }
  | { type: 'tool_result'; data: ToolResultEvent }
  | { type: 'citation'; data: CitationEvent }
  | { type: 'usage'; data: UsageEvent }
  | { type: 'error'; data: ErrorEvent }
  | { type: 'done'; data: DoneEvent }
  | { type: 'memory.updated'; data: MemoryUpdatedEvent }
  | { type: 'unknown'; data: { event: string; raw: unknown } }

// ---------- 图模型（zportico_with_graph） ----------

export interface GraphModelSummary {
  id: string
  name: string
  graph_hash: string
  node_count: number
  edge_count: number
  review_injected: boolean
  source?: string
}

export interface GraphNodeSnapshot {
  status: string
  attempt: number
  output?: unknown
  error?: string | null
  question?: string | null
}

export interface GraphEdgeSnapshot {
  delivered: boolean
  verdict?: unknown
  data?: unknown
}

export interface GraphSnapshot {
  graph_id: string
  graph_hash: string
  run_status: string
  usage?: {
    input_tokens: number
    output_tokens: number
    cost_usd?: number | null
  }
  nodes: Record<string, GraphNodeSnapshot>
  edges: Record<string, GraphEdgeSnapshot>
}

export interface GraphModelDetail extends GraphModelSummary {
  dsl_json: string
  review_node: string | null
  nodes: string[]
  edges: Array<{ id: string; from: string; to: string; to_port: string }>
}

// ---------- 价目表与对账 ----------

/** 单价的字段名（每 1M tokens），与后端 `kernel/pricing.py` 的 `RATE_KEYS` 一致。 */
export type PricingRateKey =
  | 'input'
  | 'output'
  | 'cached_read'
  | 'cached_write'
  | 'cached_write_5m'
  | 'cached_write_1h'

export interface PricingRates {
  input: number
  output: number
  cached_read: number
  cached_write: number
  cached_write_5m: number
  cached_write_1h: number
}

/** 长度档：`when` 命中就用这里的单价覆盖基础档（半开区间）。 */
export interface PricingTier {
  when?: {
    input_lt?: number
    input_gte?: number
    output_lt?: number
    output_gte?: number
  }
  input?: number
  output?: number
  cached_read?: number
  cached_write?: number
  cached_write_5m?: number
  cached_write_1h?: number
}

/** 分时档：落在高峰时段时整行单价乘 `factor`。 */
export interface PricingPeak {
  factor: number
  timezone?: string
  /** `HH:MM-HH:MM`。 */
  windows: string[]
  /** ISO：周一 1 … 周日 7。 */
  weekdays?: number[]
  /** 本地日期 `YYYY-MM-DD`。 */
  holidays?: string[]
}

export interface PricingRow {
  /** 合并后的单价（6 个字段都在，缺的是 0）。 */
  rates: PricingRates
  /** 手写的来源说明（例如「官方挂牌价」）。 */
  source?: string
  tiers: PricingTier[]
  peak: PricingPeak | null
  /** 每个字段最后被哪一层改写：builtin / budgets / plugin。显示用，不参与计算。 */
  origins: Record<string, string>
}

/** GET /api/v1/pricing：合并后的价目表 + 这份部署的覆盖。 */
export interface PricingResponse {
  price_version: string
  version: string
  tier_version: string
  currency: string
  book_currency?: string | null
  exchange_rates?: Record<string, number>
  /** 表里有没有 tiers/peak（有就必须给 tier_version）。 */
  has_tier_rules: boolean
  /** 按型号一行（兼容旧形状；界面用 `effective`）。 */
  rows: Array<PricingRow & { key: string }>
  /** 注册表里有部署、但价目表里没有的型号：这些调用记 NULL。 */
  unpriced: string[]
  /** `provider/model → 合并结果`。 */
  effective: Record<string, PricingRow>
  /** `budgets.yaml` 里这份部署实际写了什么（不含内置表）。 */
  budgets: {
    path: string
    exists: boolean
    pricing: Record<string, Partial<PricingRates> & { tiers?: PricingTier[]; peak?: PricingPeak | null }>
    version: string
    tier_version: string
    /** 脱敏后的原文（写回会冲掉注释，先给人看）。 */
    raw?: string
    error?: string
  }
}

/** PUT /api/v1/pricing：写 budgets.yaml 的 pricing: 段。 */
export interface PricingWritePayload {
  pricing: Record<string, Record<string, unknown>>
  /** 改价必须换它（后端会拒绝同版本两套价）。 */
  version?: string
  /** 改 tiers/peak 必须换它。 */
  tier_version?: string
}

export interface PricingWriteResponse {
  write: { path: string; backup: string | null; changed: boolean }
  applied: { vendors?: number; aliases?: string[]; reloaded: string[]; skipped: string[] }
  pricing: PricingResponse
}

/** POST /api/v1/usage/reprice 的请求体（缺省 dry-run）。 */
export interface RepricePayload {
  since?: string
  until?: string
  dry_run?: boolean
  force?: boolean
  limit?: number
}

export interface RepriceSnapshot {
  request_id: string
  price_version: string
  cost_usd: number
  cost_currency: string
  created_at: string
}

export interface RepriceResponse {
  price_version: string
  currency: string
  since?: string | null
  until?: string | null
  dry_run: boolean
  scanned: number
  written: number
  /** 当前表里没配价、没算进去的明细数。 */
  unpriced_requests: number
  changed: number
  cost_before: number
  cost_after: number
  delta: number
  /** 按原来的价目表版本分组：一眼看出是哪次改价造成的差额。 */
  groups: Record<
    string,
    { requests: number; cost_before: number; cost_after: number; unpriced: number }
  >
  snapshots: RepriceSnapshot[]
}

/** GET /api/v1/usage/snapshots：快照与原账并排（按 request_id 对齐）。 */
export interface SnapshotRow {
  request_id: string
  /** 快照里的金额与版本（按当前价目表算的）。 */
  price_version: string
  cost_usd: number
  cost_currency: string
  created_at: string
  /** 原账（usage_events）里那一行；明细被清理时为空。 */
  ts?: string | null
  provider?: string | null
  model?: string | null
  alias?: string | null
  input_tokens?: number | null
  output_tokens?: number | null
  cached_tokens?: number | null
  cost_before?: number | null
  price_version_before?: string | null
  /** cost_usd - cost_before。 */
  delta?: number | null
}

export interface SnapshotListResponse {
  items: SnapshotRow[]
  price_version?: string
  currency?: string
}

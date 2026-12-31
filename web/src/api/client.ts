/**
 * REST 客户端：统一前缀、统一错误体。
 *
 * 网关的错误体固定是 { error: { code, message, request_id } }，
 * 这里把它转成 ApiError，界面直接读 code / message / retryable。
 */

import type {
  AgentSettingsResponse,
  Attachment,
  AttachmentListResponse,
  AutoResumeResponse,
  AuthStatus,
  Project,
  ProjectSyncResponse,
  ProjectsResponse,
  ProjectInstructions,
  PendingResponse,
  ProjectEnvRepairResult,
  ProjectEnvStatus,
  ProjectSandboxOverrides,
  ProjectSandboxPolicy,
  ApiErrorBody,
  ApprovalDecision,
  CatalogResponse,
  DeploymentSetting,
  EventListResponse,
  HealthResponse,
  Message,
  ModelsResponse,
  Page,
  PluginInfo,
  Session,
  SessionFolder,
  SessionPulseResponse,
  SessionStatusResponse,
  SkillInstallResponse,
  SkillListResponse,
  McpDiscoverResponse,
  McpListResponse,
  McpServerPayload,
  McpWriteResponse,
  WorktreeStatusResponse,
  WorkspacesResponse,
  FileListResponse,
  FileContentResponse,
  FileDiffResponse,
  GraphModelDetail,
  GraphModelSummary,
  GraphSnapshot,
  UsageTurnsResponse,
  PricingResponse,
  PricingWritePayload,
  PricingWriteResponse,
  RepricePayload,
  RepriceResponse,
  SnapshotListResponse,
  SettingsRaw,
  SettingsSnapshot,
  SettingsWriteResponse,
  ToolApproval,
  ToolApprovalListResponse,
  HumanInput,
  HumanInputListResponse,
  ToolListResponse,
  InboxItem,
  TurnFilesResponse,
  TurnIndexResponse,
  TurnResponse,
  VendorSetting,
  WebSettings,
  WorkTokenDetail,
  WorkTokenListResponse,
  WorkTokenOptions,
  WorkTokenCredentialOption,
  WorkCredentialVerifyResult,
  SessionWorkTokens,
  ProjectWorkTokens,
  SessionAccessPayload,
  AuthzDecision,
  AuthzAuditResponse,
} from './types'

const BASE = '/api/v1'

/** 网关返回的错误。 */
export class ApiError extends Error {
  readonly code: string
  readonly requestId?: string
  readonly status: number
  readonly retryable: boolean
  /** 网关附带的明细（例如旧页面的 build / 协议版本）。 */
  readonly details?: Record<string, unknown>

  constructor(
    message: string,
    opts: {
      code?: string
      requestId?: string
      status?: number
      retryable?: boolean
      details?: Record<string, unknown>
    } = {},
  ) {
    super(message)
    this.name = 'ApiError'
    this.code = opts.code ?? 'unknown_error'
    this.requestId = opts.requestId
    this.status = opts.status ?? 0
    this.retryable = opts.retryable ?? false
    this.details = opts.details
  }
}

/** 判断是不是可以重试的错误。 */
export function isRetryable(err: unknown): boolean {
  if (err instanceof ApiError) return err.retryable || err.status === 0 || err.status >= 500
  return false
}

/** 读网关的统一错误体；不是 JSON 就当没有。 */
export async function readErrorBody(res: Response): Promise<ApiErrorBody | null> {
  try {
    return (await res.json()) as ApiErrorBody
  } catch {
    return null
  }
}

async function toApiError(res: Response): Promise<ApiError> {
  const body = await readErrorBody(res)
  const detail = body?.error
  return new ApiError(detail?.message || `请求失败（HTTP ${res.status}）`, {
    code: detail?.code ?? 'http_error',
    requestId: detail?.request_id,
    status: res.status,
    retryable: res.status >= 500 || res.status === 429,
    details: detail?.details,
  })
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers)
  if (init.body !== undefined && !headers.has('content-type')) {
    headers.set('content-type', 'application/json')
  }
  const res = await fetch(`${BASE}${path}`, { ...init, headers, credentials: 'same-origin' })
  if (res.status === 401 && !path.startsWith('/auth/') && typeof window !== 'undefined') {
    window.dispatchEvent(new Event('portico:unauthorized'))
  }
  if (!res.ok) throw await toApiError(res)
  if (res.status === 204) return undefined as T
  return (await res.json()) as T
}

function query(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === '') continue
    search.set(key, String(value))
  }
  const qs = search.toString()
  return qs ? `?${qs}` : ''
}

/** 网关 REST 接口。 */
export const api = {
  authStatus: () => request<AuthStatus>('/auth/status'),

  login: (password: string) =>
    request<AuthStatus>('/auth/login', {
      method: 'POST',
      body: JSON.stringify({ password }),
    }),

  logout: () => request<AuthStatus>('/auth/logout', { method: 'POST' }),

  health: () => request<HealthResponse>('/health'),

  models: () => request<ModelsResponse>('/models'),

  listSessions: (opts: {
    cursor?: string
    limit?: number
    q?: string
    folderId?: string
    archived?: boolean
  } = {}) =>
    request<Page<Session>>(
      `/sessions${query({
        cursor: opts.cursor,
        limit: opts.limit,
        q: opts.q,
        folder_id: opts.folderId,
        archived: opts.archived ? 'true' : undefined,
      })}`,
    ),

  /**
   * 归档目录（系统按周建；只读，没有新建/删除接口）。
   *
   * 不分层时一次返回**两层全量**（周目录 + 项目目录），前端自己按 `parent_id` 拼树；
   * 传 `level: 'week'` 只要第一层，传 `parentId` 只要某一周下的项目目录。
   */
  listSessionFolders: (opts: { scope?: string; parentId?: string; level?: 'week' } = {}) =>
    request<{ items: SessionFolder[] }>(
      `/session-folders${query({
        scope: opts.scope,
        parent_id: opts.parentId,
        level: opts.level,
      })}`,
    ),

  createSession: (body: {
    title?: string
    model?: string
    project_id?: string
    graph_model_id?: string
  } = {}) =>
    request<Session>('/sessions', { method: 'POST', body: JSON.stringify(body) }),

  // ---------- 图模型（zportico_with_graph） ----------

  listGraphModels: () => request<{ models: GraphModelSummary[] }>('/graph-models'),

  getGraphModel: (id: string) =>
    request<GraphModelDetail>(`/graph-models/${encodeURIComponent(id)}`),

  createGraphModel: (body: unknown) =>
    request<GraphModelSummary>('/graph-models', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  updateGraphModel: (id: string, body: unknown) =>
    request<GraphModelSummary>(`/graph-models/${encodeURIComponent(id)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),

  deleteGraphModel: (id: string) =>
    request<{ deleted: string }>(`/graph-models/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    }),

  /** 人工决策：批准/驳回等待节点；answer 用于 graph_ask_user 回填答案。 */
  decideGraphNode: (
    sessionId: string,
    nodeId: string,
    decision: 'approved' | 'rejected',
    answer?: string,
  ) =>
    request<{ node_id: string; status: string; run_status: string; output?: unknown }>(
      `/sessions/${encodeURIComponent(sessionId)}/graph/nodes/${encodeURIComponent(nodeId)}/decision`,
      {
        method: 'POST',
        body: JSON.stringify({ decision, ...(answer !== undefined ? { answer } : {}) }),
      },
    ),

  /** 会话图运行态快照；未绑定图（404）返回 null。 */
  getSessionGraph: async (id: string): Promise<GraphSnapshot | null> => {
    try {
      return await request<GraphSnapshot>(`/sessions/${encodeURIComponent(id)}/graph`)
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) return null
      throw err
    }
  },

  listProjects: () => request<ProjectsResponse>('/projects'),

  createProject: (body: { name?: string; workspace: string; repo_url: string }) =>
    request<Project>('/projects', { method: 'POST', body: JSON.stringify(body) }),

  /** Web 搜索配置（含当前生效后端与密钥是否已配置）。 */
  getWebSettings: () => request<WebSettings>('/settings/web'),

  /** 写入 Web 搜索配置并重载 tools.web。 */
  putWebSettings: (web: WebSettings['config']) =>
    request<SettingsWriteResponse>('/settings/web', {
      method: 'PUT',
      body: JSON.stringify({ web }),
    }),

  /** 项目根 AGENTS.md 原文（面板「项目 Agent 配置」）。 */
  getProjectInstructions: (id: string) =>
    request<ProjectInstructions>(`/projects/${encodeURIComponent(id)}/instructions`),

  /** 写入项目根 AGENTS.md；下一轮对话立即生效。 */
  putProjectInstructions: (id: string, text: string) =>
    request<ProjectInstructions>(`/projects/${encodeURIComponent(id)}/instructions`, {
      method: 'PUT',
      body: JSON.stringify({ text }),
    }),

  /** 项目级沙箱权限覆盖（含全局继承值与最终生效值）。 */
  getProjectSandbox: (id: string) =>
    request<ProjectSandboxPolicy>(`/projects/${encodeURIComponent(id)}/agent`),

  /** 写入项目级沙箱覆盖；空对象 = 清除覆盖、完全继承全局。放宽会 400。 */
  putProjectSandbox: (id: string, agent: ProjectSandboxOverrides) =>
    request<ProjectSandboxPolicy>(`/projects/${encodeURIComponent(id)}/agent`, {
      method: 'PUT',
      body: JSON.stringify({ agent }),
    }),
  /** 项目共享环境状态（只读）。 */
  getProjectEnv: (id: string) =>
    request<ProjectEnvStatus>(`/projects/${encodeURIComponent(id)}/env`),

  /** 重建项目共享环境：留空 step = 清单里全部步骤；force = 新代际强制重建。 */
  repairProjectEnv: (id: string, body: { step?: string; force?: boolean } = {}) =>
    request<{ results: ProjectEnvRepairResult[]; message?: string }>(
      `/projects/${encodeURIComponent(id)}/env/repair`,
      { method: 'POST', body: JSON.stringify(body) },
    ),

  syncProject: (id: string) =>
    request<ProjectSyncResponse>(`/projects/${encodeURIComponent(id)}/sync`, { method: 'POST' }),

  // ---------- 工作令牌 ----------

  listWorkTokens: () => request<WorkTokenListResponse>('/work-tokens'),

  workTokenOptions: () => request<WorkTokenOptions>('/work-tokens/options'),

  listWorkCredentials: () =>
    request<{ items: WorkTokenCredentialOption[] }>('/work-credentials'),

  registerWorkCredential: (body: {
    name: string
    platform: 'github' | 'gitlab' | 'generic'
    kind: 'pat' | 'ssh' | 'api_key'
    label?: string
  }) =>
    request<WorkTokenCredentialOption>('/work-credentials', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  deleteWorkCredential: (name: string, deleteSecret = false) =>
    request<void>(
      `/work-credentials/${encodeURIComponent(name)}?delete_secret=${deleteSecret ? 'true' : 'false'}`,
      { method: 'DELETE' },
    ),

  verifyWorkCredential: (name: string, remote?: string) =>
    request<WorkCredentialVerifyResult>(
      `/work-credentials/${encodeURIComponent(name)}/verify`,
      { method: 'POST', body: JSON.stringify({ remote: remote?.trim() || null }) },
    ),

  getWorkToken: (id: string) =>
    request<WorkTokenDetail>(`/work-tokens/${encodeURIComponent(id)}`),

  createWorkToken: (body: {
    name: string
    description?: string
    grants: Record<string, unknown>
    enabled?: boolean
    expires_at?: string | null
  }) =>
    request<WorkTokenDetail>('/work-tokens', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  updateWorkToken: (
    id: string,
    body: {
      name?: string
      description?: string
      grants?: Record<string, unknown>
      enabled?: boolean
      expires_at?: string | null
      expected_version?: number
    },
  ) =>
    request<WorkTokenDetail>(`/work-tokens/${encodeURIComponent(id)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),

  disableWorkToken: (id: string) =>
    request<WorkTokenDetail>(`/work-tokens/${encodeURIComponent(id)}/disable`, {
      method: 'POST',
    }),

  enableWorkToken: (id: string) =>
    request<WorkTokenDetail>(`/work-tokens/${encodeURIComponent(id)}/enable`, {
      method: 'POST',
    }),

  duplicateWorkToken: (id: string) =>
    request<WorkTokenDetail>(`/work-tokens/${encodeURIComponent(id)}/duplicate`, {
      method: 'POST',
    }),

  deleteWorkToken: (id: string) =>
    request<void>(`/work-tokens/${encodeURIComponent(id)}?confirm=${encodeURIComponent(id)}`, {
      method: 'DELETE',
    }),

  getSessionWorkTokens: (sessionId: string) =>
    request<SessionWorkTokens>(`/sessions/${encodeURIComponent(sessionId)}/work-tokens`),

  putSessionWorkTokens: (sessionId: string, tokenIds: string[], inheritProject?: boolean) =>
    request<SessionWorkTokens>(`/sessions/${encodeURIComponent(sessionId)}/work-tokens`, {
      method: 'PUT',
      body: JSON.stringify({
        token_ids: tokenIds,
        ...(inheritProject === undefined ? {} : { inherit_project: inheritProject }),
      }),
    }),

  getProjectWorkTokens: (projectId: string) =>
    request<ProjectWorkTokens>(`/projects/${encodeURIComponent(projectId)}/work-tokens`),

  putProjectWorkTokens: (projectId: string, tokenIds: string[]) =>
    request<ProjectWorkTokens>(`/projects/${encodeURIComponent(projectId)}/work-tokens`, {
      method: 'PUT',
      body: JSON.stringify({ token_ids: tokenIds }),
    }),

  getSessionAccess: (sessionId: string) =>
    request<SessionAccessPayload>(`/sessions/${encodeURIComponent(sessionId)}/access`),

  checkSessionAccess: (
    sessionId: string,
    body: {
      resource_type: 'tool' | 'path' | 'repo' | 'host' | 'secret' | 'skill'
      resource: string
      action?: string
      branch?: string
    },
  ) =>
    request<AuthzDecision>(`/sessions/${encodeURIComponent(sessionId)}/access/check`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  listAuthzAudit: (params: { sessionId?: string; decision?: 'allow' | 'deny'; limit?: number } = {}) => {
    const query = new URLSearchParams()
    if (params.sessionId) query.set('session_id', params.sessionId)
    if (params.decision) query.set('decision', params.decision)
    if (params.limit) query.set('limit', String(params.limit))
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return request<AuthzAuditResponse>(`/authz/audit${suffix}`)
  },

  workspaces: () => request<WorkspacesResponse>('/workspaces'),

  getSession: (id: string) => request<Session>(`/sessions/${encodeURIComponent(id)}`),

  updateSession: (id: string, body: { title?: string; model?: string }) =>
    request<Session>(`/sessions/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),

  compactSession: (sessionId: string) =>
    request<{ summary: string; through_seq: number; dropped_items: number }>(
      `/sessions/${encodeURIComponent(sessionId)}/compact`,
      { method: 'POST', body: JSON.stringify({}) },
    ),

  /**
   * 重置会话上下文（`/reset`）：模型从零开始，工作区与 worktree 不动。
   *
   * 只推 `compacted_through_seq`，消息与事件不删——界面上历史还在，模型看不到。
   */
  resetSessionContext: (sessionId: string) =>
    request<{ reset: boolean; through_seq: number; dropped_items: number; note: string }>(
      `/sessions/${encodeURIComponent(sessionId)}/context/reset`,
      { method: 'POST', body: JSON.stringify({}) },
    ),

  deleteSession: (id: string, opts: { confirm?: boolean } = {}) =>
    request<void>(
      `/sessions/${encodeURIComponent(id)}${opts.confirm ? '?confirm=true' : ''}`,
      { method: 'DELETE' },
    ),

  /** 整会话轮次索引（轮次导航用；不依赖已加载的消息页）。 */
  listTurns: (id: string) =>
    request<TurnIndexResponse>(`/sessions/${encodeURIComponent(id)}/turns`),

  /**
   * 整会话按轮汇总的产出文件（「本轮产出」卡片用）。
   *
   * 与消息分页无关：只加载最新一页时，更早轮次的卡片也拿得到。
   * 后缀白名单由服务端配置（`agent.deliverable_extensions`）决定。
   */
  turnFiles: (id: string) =>
    request<TurnFilesResponse>(`/sessions/${encodeURIComponent(id)}/turn-files`),

  /** 会话收件箱：正在生成时排队的消息（落库，刷新不丢）。 */
  // ---------- 附件（对齐 DSH 的 attachment） ----------

  listAttachments: (sessionId: string) =>
    request<AttachmentListResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/attachments`,
    ),

  /**
   * 上传附件：原始字节直接当 body，文件名与类型走请求头。
   *
   * 不用 FormData：网关那边收的是裸流（边收边落盘），这样几 MB 的图也不需要在
   * 服务端先拼成完整 multipart 再解析。
   */
  uploadAttachment: (sessionId: string, file: File) =>
    request<Attachment>(
      `/sessions/${encodeURIComponent(sessionId)}/attachments?filename=${encodeURIComponent(
        file.name,
      )}`,
      {
        method: 'POST',
        body: file,
        headers: {
          'content-type': file.type || 'application/octet-stream',
          'x-portico-filename': encodeURIComponent(file.name),
          'x-portico-mime': file.type || 'application/octet-stream',
        },
      },
    ),

  deleteAttachment: (sessionId: string, attachmentId: string) =>
    request<void>(
      `/sessions/${encodeURIComponent(sessionId)}/attachments/${encodeURIComponent(attachmentId)}`,
      { method: 'DELETE' },
    ),

  listInbox: (sessionId: string) =>
    request<{ items: InboxItem[] }>(`/sessions/${encodeURIComponent(sessionId)}/inbox`),

  /** 把一条消息排进收件箱（next_turn 下一轮 / next_step 插话）。 */
  postInbox: (sessionId: string, text: string, target: 'next_turn' | 'next_step' = 'next_turn') =>
    request<InboxItem>(`/sessions/${encodeURIComponent(sessionId)}/inbox`, {
      method: 'POST',
      body: JSON.stringify({ text, target }),
    }),

  deleteInbox: (sessionId: string, itemId: string) =>
    request<void>(
      `/sessions/${encodeURIComponent(sessionId)}/inbox/${encodeURIComponent(itemId)}`,
      { method: 'DELETE' },
    ),

  /** 把排队的下一轮消息提升为插话。 */
  steerInbox: (sessionId: string, itemId: string) =>
    request<InboxItem>(
      `/sessions/${encodeURIComponent(sessionId)}/inbox/${encodeURIComponent(itemId)}/steer`,
      { method: 'POST' },
    ),

  /**
   * 服务端停止这一轮生成（取消执行，不只是断开连接）。
   *
   * 队列按 DSH 的 keepInbox 处理：省略 `keep_inbox` = 丢弃排队输入（默认），
   * `keepInbox=true` 才保留队列。响应里的 `discarded` 是被丢掉的排队条数，
   * `goal_paused` 表示这次取消会按 cancel → pause 把 goal 暂停（goal 仍 active
   * 时成立），界面据此提示「目标已暂停」。
   */
  stopChat: (sessionId: string, keepInbox = false) =>
    request<{
      stopped: boolean
      session_id: string
      request_id: string | null
      discarded: number
      goal_paused: boolean
    }>('/chat/stop', {
      method: 'POST',
      body: JSON.stringify(keepInbox ? { session_id: sessionId, keep_inbox: true } : { session_id: sessionId }),
    }),

  /** 会话运行状态：服务端是否仍在生成（刷新/换标签页后仍然准确）。 */
  getSessionStatus: (sessionId: string) =>
    request<SessionStatusResponse>(`/sessions/${encodeURIComponent(sessionId)}/status`),

  /**
   * 一次拿全会话轮询状态：status + inbox + 审批 + 提问 + goal + todos。
   * 前端只保留这一条会话级轮询（外加跨会话的 /pending）。
   */
  sessionPulse: (sessionId: string) =>
    request<SessionPulseResponse>(`/sessions/${encodeURIComponent(sessionId)}/pulse`),

  /** 跨会话待处理项（审批 + 提问），带会话标题。 */
  pending: () => request<PendingResponse>('/pending'),

  /** 会话的 worktree 状态：分支、脏标记、领先提交与变更文件。 */
  getWorktree: (id: string) =>
    request<WorktreeStatusResponse>(`/sessions/${encodeURIComponent(id)}/worktree`),

  /** 工作区目录列表（跳过敏感与噪声目录）。 */
  listFiles: (id: string, path = '.') =>
    request<FileListResponse>(
      `/sessions/${encodeURIComponent(id)}/files?path=${encodeURIComponent(path)}`,
    ),

  /** 技能目录；传 sessionId 时按该会话工作区发现。 */
  listSkills: (sessionId?: string) =>
    request<SkillListResponse>(
      `/skills${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''}`,
    ),

  /** 启用 / 停用技能。 */
  setSkillEnabled: (name: string, enabled: boolean) =>
    request<{ name: string; enabled: boolean }>(`/skills/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: JSON.stringify({ enabled }),
    }),

  /** 上传安装技能：.zip 或单个 SKILL.md（原始字节 + 头里带文件名）。 */
  installSkill: (file: File, overwrite = false) =>
    request<SkillInstallResponse>(`/skills?overwrite=${overwrite ? 'true' : 'false'}`, {
      method: 'POST',
      body: file,
      headers: {
        'content-type': file.type || 'application/octet-stream',
        'x-portico-filename': encodeURIComponent(file.name),
      },
    }),

  /** 删除上传到用户目录的技能（工作区与自带技能只读）。 */
  deleteSkill: (name: string) =>
    request<{ name: string; enabled: boolean }>(`/skills/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    }),

  /** MCP server 注册表（env 值只有占位符）。 */
  listMcpServers: () => request<McpListResponse>('/settings/mcp'),

  /** 新增 / 修改一个 MCP server；env 值传 `***` 表示沿用已保存的值。 */
  saveMcpServer: (name: string, server: McpServerPayload) =>
    request<McpWriteResponse>(`/settings/mcp/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: JSON.stringify({ server }),
    }),

  deleteMcpServer: (name: string) =>
    request<{ name: string; deleted: boolean; applied: { reloaded: string[]; skipped: string[] } }>(
      `/settings/mcp/${encodeURIComponent(name)}`,
      { method: 'DELETE' },
    ),

  /** 连上 server 跑 tools/list，并把工具写回注册表。 */
  discoverMcpTools: (name: string, save = true) =>
    request<McpDiscoverResponse>(
      `/settings/mcp/${encodeURIComponent(name)}/discover?save=${save ? 'true' : 'false'}`,
      { method: 'POST' },
    ),

  /** 每轮用量（M4-c）：token / 费用 / step 数 + 会话总计。 */
  getGoal: (id: string) =>
    request<import('./types').GoalResponse>(`/sessions/${encodeURIComponent(id)}/goal`),

  /** 当前会话任务树。 */
  getTodos: (id: string) =>
    request<import('./types').TodosResponse>(`/sessions/${encodeURIComponent(id)}/todos`),

  /** 人工控制 goal：create / resume / pause / clear。 */
  goalAction: (
    id: string,
    action: 'create' | 'resume' | 'pause' | 'clear',
    extra?: { objective?: string; max_goal_rounds?: number },
  ) =>
    request<import('./types').GoalResponse>(`/sessions/${encodeURIComponent(id)}/goal`, {
      method: 'POST',
      body: JSON.stringify({ action, ...extra }),
    }),

  usageTurns: (id: string) =>
    request<UsageTurnsResponse>(`/sessions/${encodeURIComponent(id)}/usage/turns`),

  /** 读工作区里的文本文件（≤1 MiB，二进制拒绝）。 */
  readFile: (id: string, path: string) =>
    request<FileContentResponse>(
      `/sessions/${encodeURIComponent(id)}/file?path=${encodeURIComponent(path)}`,
    ),

  /** 单文件统一 diff（工作树相对基线，含未提交/未跟踪）。 */
  getFileDiff: (id: string, path: string) =>
    request<FileDiffResponse>(
      `/sessions/${encodeURIComponent(id)}/diff?path=${encodeURIComponent(path)}`,
    ),

  /** 不带游标返回最新一页；`before` 取更早的一页（next_cursor 即更早页游标）。 */
  listMessages: (id: string, opts: { before?: string; cursor?: string; limit?: number } = {}) =>
    request<Page<Message>>(
      `/sessions/${encodeURIComponent(id)}/messages${query({
        before: opts.before,
        cursor: opts.cursor,
        limit: opts.limit,
      })}`,
    ),

  /** 重读模型注册表：改完 models.yaml 不用重启网关。 */
  reloadModels: () => request<ModelsResponse>('/models/reload', { method: 'POST' }),

  /** 模型目录：按厂商动态发现的型号，带功能分类与免费标记。 */
  catalog: () => request<CatalogResponse>('/catalog'),

  /** 重新发现模型目录。 */
  reloadCatalog: () => request<CatalogResponse>('/catalog/reload', { method: 'POST' }),

  /** 会话事件流（列表接口返回的是瘦身载荷）。 */
  listEvents: (
    sessionId: string,
    opts: { cursor?: string; limit?: number; types?: string } = {},
  ) =>
    request<EventListResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/events${query({
        cursor: opts.cursor,
        limit: opts.limit,
        types: opts.types,
      })}`,
    ),

  /** 一轮生成的事件流（完整载荷，用于回放）。 */
  getTurn: (sessionId: string, turnId: string) =>
    request<TurnResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}`,
    ),

  /** 重载插件：重跑 setup，改完 secrets.yaml 不用重启网关。 */
  reloadPlugin: (id: string) =>
    request<PluginInfo>(`/plugins/${encodeURIComponent(id)}/reload`, { method: 'POST' }),

  /** 网关已注册的工具（没装 tool.runtime 插件时返回 501）。 */
  tools: () => request<ToolListResponse>('/tools'),

  /** 会话里的工具审批记录。 */
  listToolApprovals: (sessionId: string, status?: string) =>
    request<ToolApprovalListResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/tool-approvals${query({ status })}`,
    ),

  listAllToolApprovals: (status = 'pending') =>
    request<ToolApprovalListResponse>(`/tool-approvals${query({ status })}`),

  /** 重启恢复卡：被中断的会话与历史报告。 */
  getAutoResume: () => request<AutoResumeResponse>('/auto-resume'),

  decideAutoResume: (
    resume: string[],
    dismiss: string[],
    options: { resumeAll?: boolean; dismissAll?: boolean } = {},
  ) =>
    request<AutoResumeResponse>('/auto-resume/decide', {
      method: 'POST',
      body: JSON.stringify({
        resume,
        dismiss,
        resume_all: options.resumeAll ?? false,
        dismiss_all: options.dismissAll ?? false,
      }),
    }),

  /** 批准 / 拒绝一次工具调用；同一个决定重复提交是幂等的。 */
  decideToolApproval: (sessionId: string, callId: string, decision: ApprovalDecision) =>
    request<ToolApproval>(
      `/sessions/${encodeURIComponent(sessionId)}/tool-approvals/${encodeURIComponent(callId)}`,
      { method: 'POST', body: JSON.stringify({ decision }) },
    ),

  // ---------- 提问通道（等答案，不是等许可） ----------

  /** 会话里待回答的问题。 */
  listHumanInputs: (sessionId: string, status?: string) =>
    request<HumanInputListResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/human-inputs${query({ status })}`,
    ),

  listAllHumanInputs: (status = 'pending') =>
    request<HumanInputListResponse>(`/human-inputs${query({ status })}`),

  /** 回答一条提问：选项文本或自由文本；同一个答案重复提交是幂等的。 */
  answerHumanInput: (sessionId: string, inputId: string, answer: string) =>
    request<HumanInput>(
      `/sessions/${encodeURIComponent(sessionId)}/human-inputs/${encodeURIComponent(inputId)}/answer`,
      { method: 'POST', body: JSON.stringify({ answer }) },
    ),

  // ---------- 配置平面 ----------

  /** 当前配置（脱敏：密钥只给名字与是否已配置）。 */
  settings: () => request<SettingsSnapshot>('/settings'),

  /** agent 段（沙箱与 worktree 边界）。 */
  agentSettings: () => request<AgentSettingsResponse>('/settings/agent'),

  /** 写入 agent 段（唯一写入器：校验 → .bak → 原子替换 → 相关插件重载）。 */
  putAgent: (agent: Record<string, unknown>) =>
    request<SettingsWriteResponse>('/settings/agent', {
      method: 'PUT',
      body: JSON.stringify({ agent }),
    }),

  /** 配置文件原文（已脱敏）；config / models / budgets 可预览，密钥文件不给看。 */
  settingsRaw: (file: 'config' | 'models' | 'budgets') =>
    request<SettingsRaw>(`/settings/raw?file=${encodeURIComponent(file)}`),

  /** 合并后的价目表（含分层来源、版本、币种、没配价的型号）。缺 meter 时 501。 */
  pricing: () => request<PricingResponse>('/pricing'),

  /** 写 budgets.yaml 的 pricing: 段（唯一写入器：校验 → .bak → 原子替换 → 重载 meter）。 */
  putPricing: (payload: PricingWritePayload) =>
    request<PricingWriteResponse>('/pricing', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),

  /** 按当前价目表重算历史明细；缺省 dry-run（只报差额，不落库）。 */
  repriceUsage: (payload: RepricePayload = {}) =>
    request<RepriceResponse>('/usage/reprice', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  /** 对账快照与原账并排（按 request_id 对齐）。 */
  usageSnapshots: (
    opts: { since?: string; until?: string; price_version?: string; request_id?: string; limit?: number } = {},
  ) =>
    request<SnapshotListResponse>(
      `/usage/snapshots${query({
        since: opts.since,
        until: opts.until,
        price_version: opts.price_version,
        request_id: opts.request_id,
        limit: opts.limit,
      })}`,
    ),

  /** 整体替换厂商表。 */
  putVendors: (vendors: VendorSetting[]) =>
    request<SettingsWriteResponse>('/settings/vendors', {
      method: 'PUT',
      body: JSON.stringify({ vendors }),
    }),

  /** 整体替换模型别名与路由。 */
  putModels: (
    models: Record<string, DeploymentSetting[]>,
    routing?: Record<string, unknown>,
    contextWindows?: Record<string, number>,
  ) =>
    request<SettingsWriteResponse>('/settings/models', {
      method: 'PUT',
      body: JSON.stringify({ models, routing, context_windows: contextWindows }),
    }),

  /** 写入一个密钥；响应里只有名字，值永不回显。 */
  putSecret: (name: string, value: string) =>
    request<SettingsWriteResponse>(`/settings/secrets/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: JSON.stringify({ value }),
    }),

  deleteSecret: (name: string) =>
    request<SettingsWriteResponse>(`/settings/secrets/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    }),

  /** 让磁盘上的配置重新生效。 */
  applySettings: () =>
    request<SettingsWriteResponse['applied']>('/settings/apply', { method: 'POST' }),
}

/** 会话列表里所有可选的模型别名。 */
export function modelAliases(models: ModelsResponse | undefined): string[] {
  if (!models) return []
  return Object.keys(models.aliases ?? {}).sort()
}

/** 默认模型别名：优先用 routing.default，其次用顶层 default。 */
export function defaultAlias(models: ModelsResponse | undefined): string | undefined {
  if (!models) return undefined
  return models.routing?.default ?? models.default
}

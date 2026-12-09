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
  cost_usd?: number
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
}

/** 一个会话。 */
export interface Session {
  id: string
  title: string
  model: string
  created_at: string
  updated_at: string
  message_count: number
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
  [key: string]: unknown
}

/** GET /api/v1/models 的响应。 */
export interface ModelsResponse {
  aliases: Record<string, Deployment[]>
  routing: { default?: string; [key: string]: unknown }
  default?: string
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
  max_output_tokens: number | null
  capabilities: string[]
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
  }
}

/** 请求里的消息片段。 */
export interface ChatRequestContent {
  type: 'text'
  text: string
}

/** 请求里的条目。目前只有用户消息一种形态。 */
export interface ChatRequestItem {
  type: 'message'
  role: 'user'
  content: ChatRequestContent[]
}

/** POST /api/v1/chat/stream 的请求体。 */
export interface ChatStreamRequest {
  session_id?: string
  model?: string
  items: ChatRequestItem[]
  params?: Record<string, unknown>
  metadata?: Record<string, unknown>
  /** 断线续传：重连时带上。 */
  resume?: boolean
  /** 断线续传：本次生成的服务端标识。 */
  generation_id?: string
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

export interface ToolResultEvent {
  call_id: string
  output: unknown
  status: string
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
  | { type: 'text.delta'; data: TextDeltaEvent }
  | { type: 'reasoning.delta'; data: TextDeltaEvent }
  | { type: 'tool_call.delta'; data: ToolCallDeltaEvent }
  | { type: 'tool_call.done'; data: ToolCallDoneEvent }
  | { type: 'tool_result'; data: ToolResultEvent }
  | { type: 'citation'; data: CitationEvent }
  | { type: 'usage'; data: UsageEvent }
  | { type: 'error'; data: ErrorEvent }
  | { type: 'done'; data: DoneEvent }
  | { type: 'memory.updated'; data: MemoryUpdatedEvent }
  | { type: 'unknown'; data: { event: string; raw: unknown } }

/**
 * 当前会话的流式状态：用本地 reducer 管，不进 TanStack Query。
 *
 * 服务端数据（会话、消息、模型）走 Query；这里只管"正在生成的那条消息"。
 */

import type {
  CitationEvent,
  ErrorEvent,
  StreamEvent,
  ToolFailure,
  Usage,
} from '../../api/types'

/** 一次生成的状态机。 */
export type StreamStatus = 'idle' | 'streaming' | 'done' | 'error' | 'stopped'

/** 工具调用卡片。 */
export interface ToolCallState {
  call_id: string
  name: string
  /** 参数的 JSON 文本（流式拼接或服务端给的对象序列化而来）。 */
  arguments: string
  requires_approval: boolean
  /** 正在等人工确认：网关已经挂起，等用户点批准或拒绝。 */
  awaitingApproval?: boolean
  /** 正在等用户回答（提问通道）：网关挂起，等一个答案而不是一个许可。 */
  awaitingAnswer?: boolean
  /** 提问的记录 id（回答端点用它）。 */
  inputId?: string
  /** 提问正文（服务端给的）。 */
  question?: string
  /** 提问的候选项；空表示只收自由文本。 */
  options?: string[]
  /** 挂起原因（服务端给的说明）。 */
  reason?: string
  output?: unknown
  status?: string
  /** 展示元数据（path / diff / exit_code / duration_ms），工具卡按它渲染。 */
  meta?: Record<string, unknown>
  /** 失败时的结构化错误 `{ name, code, reason? }`（判据 11）。 */
  error?: ToolFailure
}

/** 流式状态。 */
export interface StreamState {
  status: StreamStatus
  sessionId: string | null
  messageId: string | null
  alias: string | null
  provider: string | null
  model: string | null
  generationId: string | null
  /** 正文。 */
  text: string
  /** 推理内容（界面里默认折叠）。 */
  reasoning: string
  tools: ToolCallState[]
  citations: CitationEvent[]
  usage: Usage | null
  error: ErrorEvent | null
  finishReason: string | null
  /** 用户点了"停止"。 */
  stopped: boolean
  lastEventId: string | null
}

export const initialStreamState: StreamState = {
  status: 'idle',
  sessionId: null,
  messageId: null,
  alias: null,
  provider: null,
  model: null,
  generationId: null,
  text: '',
  reasoning: '',
  tools: [],
  citations: [],
  usage: null,
  error: null,
  finishReason: null,
  stopped: false,
  lastEventId: null,
}

/** reducer 的动作。 */
export type StreamAction =
  /** 开始一次新的生成（`sessionId` 是这一轮归属的会话）。 */
  | { type: 'start'; generationId?: string | null; sessionId?: string | null }
  /** 增量文本（已按动画帧合并）。 */
  | { type: 'delta'; text?: string; reasoning?: string }
  /** 一个完整事件。 */
  | { type: 'event'; event: StreamEvent }
  /** 用户点了"停止"。 */
  | { type: 'abort' }
  /** 连接彻底断了，提示重新生成。 */
  | { type: 'fail'; code: string; message: string; retryable: boolean }
  /** 用户对挂起的工具调用做了决定（本地先把按钮收起来）。 */
  | { type: 'toolDecided'; callId: string; decision: 'approve' | 'deny' | 'always' }
  /** 把「这一轮较早的那一段」并到当前状态前面（回到前台时后台补齐完成后用）。 */
  | { type: 'mergeHead'; head: StreamState }
  /** 清空。 */
  | { type: 'reset' }

function upsertTool(tools: ToolCallState[], next: ToolCallState): ToolCallState[] {
  const index = tools.findIndex((tool) => tool.call_id === next.call_id)
  if (index === -1) return [...tools, next]
  const merged = { ...tools[index], ...next }
  const out = [...tools]
  out[index] = merged
  return out
}

function toText(value: unknown): string {
  if (typeof value === 'string') return value
  if (value === undefined || value === null) return ''
  try {
    return JSON.stringify(value)
  } catch {
    return String(value)
  }
}

/**
 * 前半段的工具卡接在前面；同一个 call_id 横跨前后两段时以后半段为准合并。
 *
 * 横跨是常态：一次工具调用的参数分片在补齐区间里，`tool.start` / `tool_result`
 * 落在最近那一段里。两段各有一张卡，直接拼会渲染成两张。
 */
function mergeHeadTools(head: ToolCallState[], tail: ToolCallState[]): ToolCallState[] {
  const out = head.map((tool) => ({ ...tool }))
  const index = new Map(out.map((tool, at) => [tool.call_id, at]))
  for (const tool of tail) {
    const at = index.get(tool.call_id)
    if (at === undefined) {
      index.set(tool.call_id, out.length)
      out.push({ ...tool })
    } else {
      out[at] = { ...out[at], ...tool }
    }
  }
  return out
}

/** 流式状态 reducer。 */
export function streamReducer(state: StreamState, action: StreamAction): StreamState {
  switch (action.type) {
    case 'start':
      return {
        ...initialStreamState,
        status: 'streaming',
        generationId: action.generationId ?? null,
        // 归属会话在开始时就记下来：不等 `session.started`，否则这段状态在
        // 拿到 session_id 之前对「属于谁」是失忆的，谁在看就渲染给谁。
        sessionId: action.sessionId ?? null,
      }

    case 'delta': {
      if (!action.text && !action.reasoning) return state
      return {
        ...state,
        status: 'streaming',
        text: state.text + (action.text ?? ''),
        reasoning: state.reasoning + (action.reasoning ?? ''),
      }
    }

    case 'event':
      return applyEvent(state, action.event)

    case 'abort':
      if (state.status !== 'streaming') return state
      return { ...state, status: 'stopped', stopped: true }

    case 'toolDecided':
      return {
        ...state,
        tools: state.tools.map((tool) =>
          tool.call_id === action.callId
            ? { ...tool, awaitingApproval: false, status: `已${DECISION_LABEL[action.decision]}` }
            : tool,
        ),
      }

    case 'fail':
      return {
        ...state,
        status: 'error',
        error: { code: action.code, message: action.message, retryable: action.retryable },
      }

    case 'mergeHead': {
      // 后台补齐回来的前半段：正文与推理按顺序接在前面，工具卡按 call_id 合并。
      // 身份字段（会话/消息/模型）只在实时状态还没有时用前半段的补上——后半段更新。
      const head = action.head
      return {
        ...state,
        sessionId: state.sessionId ?? head.sessionId,
        messageId: state.messageId ?? head.messageId,
        alias: state.alias ?? head.alias,
        provider: state.provider ?? head.provider,
        model: state.model ?? head.model,
        generationId: state.generationId ?? head.generationId,
        text: head.text + state.text,
        reasoning: head.reasoning + state.reasoning,
        tools: mergeHeadTools(head.tools, state.tools),
        citations: [...head.citations, ...state.citations],
      }
    }

    case 'reset':
      return initialStreamState

    default:
      return state
  }
}

// 审批的三个决定。措辞刻意与「人工节点的采纳/驳回」分开：审批问的是
// 「准不准执行」，带「本会话始终允许」这种粘性授权；人工节点问的是
// 「这个结论算不算数」。两处都用「批准」会让用户以为在同一个地方点两次。
const DECISION_LABEL: Record<'approve' | 'deny' | 'always', string> = {
  approve: '允许一次',
  deny: '拒绝',
  always: '本会话始终允许',
}

/** 把一个事件合并进状态。 */
export function applyEvent(state: StreamState, event: StreamEvent): StreamState {
  switch (event.type) {
    case 'session.started':
      return {
        ...state,
        status: 'streaming',
        sessionId: event.data.session_id ?? state.sessionId,
        messageId: event.data.message_id ?? state.messageId,
        alias: event.data.alias ?? state.alias,
        provider: event.data.provider ?? state.provider,
        model: event.data.model ?? state.model,
        generationId: event.data.generation_id ?? state.generationId,
      }

    case 'assistant.stream': {
      // 同步通道补历史时拿到的是无损 compact stream：一次把这一轮的分片展开。
      let text = state.text
      let reasoning = state.reasoning
      let tools = state.tools
      for (const record of event.data.records ?? []) {
        if (record.type === 'text-chunks') {
          text += record.texts.join('')
        } else if (record.type === 'reasoning-chunks') {
          reasoning += record.texts.join('')
        } else if (record.type === 'tool-call-chunks') {
          for (const chunk of record.args) {
            const existing = tools.find((tool) => tool.call_id === record.id)
            tools = upsertTool(tools, {
              call_id: record.id,
              name: record.name ?? existing?.name ?? '',
              arguments: (existing?.arguments ?? '') + chunk,
              requires_approval: existing?.requires_approval ?? false,
            })
          }
        }
      }
      return { ...state, status: 'streaming', text, reasoning, tools }
    }

    case 'text.delta':
      return { ...state, status: 'streaming', text: state.text + (event.data.text ?? '') }

    case 'text.done':
      // 服务端对这一段正文的最终裁决：退化复读会被折成占位（已经流出去的
      // 「现在调用。执行。好。」据此被替换，而不是留在气泡里）。
      return { ...state, text: event.data.text ?? state.text }

    case 'reasoning.delta':
      return { ...state, status: 'streaming', reasoning: state.reasoning + (event.data.text ?? '') }

    case 'tool_call.delta':
      return {
        ...state,
        status: 'streaming',
        tools: upsertTool(state.tools, {
          call_id: event.data.call_id,
          name: event.data.name,
          arguments: (state.tools.find((t) => t.call_id === event.data.call_id)?.arguments ?? '') +
            (event.data.arguments ?? ''),
          requires_approval:
            state.tools.find((t) => t.call_id === event.data.call_id)?.requires_approval ?? false,
        }),
      }

    case 'tool_call.done':
      return {
        ...state,
        status: 'streaming',
        tools: upsertTool(state.tools, {
          call_id: event.data.call_id,
          name: event.data.name,
          arguments: toText(event.data.arguments),
          requires_approval: Boolean(event.data.requires_approval),
        }),
      }

    case 'tool.approval_required':
      return {
        ...state,
        // 挂起等审批时这一轮已经停了：状态回到 done，停止「生成中」并让审批按钮可点；
        // 工具卡仍留在 state.tools 里等用户决定。
        status: 'done',
        tools: upsertTool(state.tools, {
          call_id: event.data.call_id,
          name: event.data.name,
          arguments: toText(event.data.arguments),
          requires_approval: true,
          awaitingApproval: true,
          reason: event.data.reason,
          status: '待确认',
        }),
      }

    case 'tool.human_input_required':
      return {
        ...state,
        // 提问同样挂起，但等的是答案：状态回到 done，卡片上渲染问题与候选项。
        status: 'done',
        tools: upsertTool(state.tools, {
          call_id: event.data.call_id,
          name: event.data.name,
          arguments: toText(event.data.arguments),
          requires_approval: false,
          awaitingAnswer: true,
          inputId: String(event.data.meta?.input_id ?? ''),
          question: String(event.data.meta?.question ?? ''),
          options: Array.isArray(event.data.meta?.options)
            ? (event.data.meta?.options as string[])
            : [],
          reason: event.data.reason,
          status: '等你回答',
        }),
      }

    case 'tool.start':
      return {
        ...state,
        status: 'streaming',
        tools: upsertTool(state.tools, {
          call_id: event.data.call_id,
          name: event.data.name ?? state.tools.find((t) => t.call_id === event.data.call_id)?.name ?? '',
          arguments:
            event.data.arguments === undefined
              ? (state.tools.find((t) => t.call_id === event.data.call_id)?.arguments ?? '')
              : toText(event.data.arguments),
          requires_approval:
            state.tools.find((t) => t.call_id === event.data.call_id)?.requires_approval ?? false,
          awaitingApproval: false,
          status: 'running',
        }),
      }

    case 'tool_result':
      return {
        ...state,
        status: 'streaming',
        tools: upsertTool(state.tools, {
          call_id: event.data.call_id,
          name:
            event.data.name ??
            state.tools.find((t) => t.call_id === event.data.call_id)?.name ??
            '',
          arguments:
            state.tools.find((t) => t.call_id === event.data.call_id)?.arguments ?? '',
          requires_approval:
            state.tools.find((t) => t.call_id === event.data.call_id)?.requires_approval ?? false,
          awaitingApproval: false,
          output: event.data.output,
          status: event.data.status,
          meta: event.data.meta,
          error: event.data.error ?? undefined,
        }),
      }

    case 'citation':
      return { ...state, citations: [...state.citations, event.data] }

    case 'usage':
      return {
        ...state,
        usage: {
          input_tokens: event.data.input_tokens ?? 0,
          output_tokens: event.data.output_tokens ?? 0,
          reasoning_tokens: event.data.reasoning_tokens ?? 0,
          cached_tokens: event.data.cached_tokens ?? 0,
          cost_usd: event.data.cost_usd ?? 0,
          cost_currency: event.data.cost_currency,
        },
      }

    case 'error':
      return {
        ...state,
        status: 'error',
        error: {
          code: event.data.code ?? 'internal_error',
          message: event.data.message ?? '',
          retryable: Boolean(event.data.retryable),
        },
      }

    case 'done':
      return {
        ...state,
        status: 'done',
        finishReason: event.data.finish_reason ?? 'stop',
        messageId: event.data.message_id ?? state.messageId,
      }

    default:
      return state
  }
}

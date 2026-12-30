/**
 * SSE 解析：自己解析 fetch + ReadableStream 拿到的字节流，不用 EventSource。
 *
 * 帧格式：id / event / data 三类字段，空行结束一帧；
 * 以冒号开头的行是注释（服务端拿它做心跳），直接忽略。
 */

import type {
  AssistantStreamEvent,
  CitationEvent,
  DoneEvent,
  ErrorEvent,
  MemoryUpdatedEvent,
  SessionStartedEvent,
  StreamEvent,
  TextDeltaEvent,
  ToolCallDeltaEvent,
  ToolCallDoneEvent,
  ToolApprovalRequiredEvent,
  ToolHumanInputRequiredEvent,
  ToolStartEvent,
  ToolResultEvent,
  UsageEvent,
} from './types'

/** 一个完整的 SSE 帧。 */
export interface SSEFrame {
  /** 最近一次 id 字段的值（断线续传要带回服务端）。 */
  id?: string
  /** 事件名，缺省是 message。 */
  event: string
  /** data 字段按 SSE 规范用换行拼接后的原始文本。 */
  data: string
}

/**
 * 增量 SSE 解析器。
 *
 * 用法：把任意切分的文本块喂给 push()，它返回这次切分里完整解析出的帧；
 * 流结束时调用 flush() 收尾。
 */
export class SSEParser {
  private buffer = ''
  private dataLines: string[] = []
  private eventName = ''
  private lastEventId: string | undefined

  /** 喂入一段文本，返回其中已经完整的帧。 */
  push(chunk: string): SSEFrame[] {
    if (!chunk) return []
    this.buffer += chunk
    const frames: SSEFrame[] = []
    for (;;) {
      const line = this._nextLine()
      if (line === null) break
      const frame = this._handleLine(line)
      if (frame) frames.push(frame)
    }
    return frames
  }

  /** 流结束时的收尾：处理残留数据并派发尚未闭合的帧。 */
  flush(): SSEFrame[] {
    const frames: SSEFrame[] = []
    if (this.buffer.length > 0) {
      const rest = this.buffer
      this.buffer = ''
      const frame = this._handleLine(rest)
      if (frame) frames.push(frame)
    }
    const pending = this._dispatch()
    if (pending) frames.push(pending)
    return frames
  }

  /** 取出一行；返回 null 表示还不够一行（等更多数据）。 */
  private _nextLine(): string | null {
    const buf = this.buffer
    let i = 0
    while (i < buf.length && buf[i] !== '\n' && buf[i] !== '\r') i += 1
    if (i >= buf.length) return null
    if (buf[i] === '\n') {
      this.buffer = buf.slice(i + 1)
      return buf.slice(0, i)
    }
    // 行尾是回车：可能是 CRLF，缓冲区末尾的回车要等下一块数据才能定性
    if (i === buf.length - 1) return null
    if (buf[i + 1] === '\n') {
      this.buffer = buf.slice(i + 2)
      return buf.slice(0, i)
    }
    this.buffer = buf.slice(i + 1)
    return buf.slice(0, i)
  }

  /** 处理一行；遇到空行时派发一帧。 */
  private _handleLine(line: string): SSEFrame | null {
    if (line === '') return this._dispatch()
    if (line.startsWith(':')) return null // 注释行（心跳）

    const colon = line.indexOf(':')
    let field: string
    let value: string
    if (colon === -1) {
      field = line
      value = ''
    } else {
      field = line.slice(0, colon)
      value = line.slice(colon + 1)
      if (value.startsWith(' ')) value = value.slice(1)
    }

    switch (field) {
      case 'event':
        this.eventName = value
        break
      case 'data':
        this.dataLines.push(value)
        break
      case 'id':
        this.lastEventId = value
        break
      default:
        break
    }
    return null
  }

  /** 派发累积的数据。 */
  private _dispatch(): SSEFrame | null {
    if (this.dataLines.length === 0) {
      this.eventName = ''
      return null
    }
    const frame: SSEFrame = {
      event: this.eventName || 'message',
      data: this.dataLines.join('\n'),
    }
    if (this.lastEventId !== undefined) frame.id = this.lastEventId
    this.dataLines = []
    this.eventName = ''
    return frame
  }
}

/** 把一帧解码成带类型的事件；无法解析时返回 null。 */
export function decodeFrame(frame: SSEFrame): StreamEvent | null {
  let payload: unknown
  try {
    payload = frame.data ? JSON.parse(frame.data) : {}
  } catch {
    return null
  }
  const data = (payload ?? {}) as Record<string, unknown>
  switch (frame.event) {
    case 'session.started':
      return { type: 'session.started', data: data as unknown as SessionStartedEvent }
    case 'assistant.stream':
      return { type: 'assistant.stream', data: data as unknown as AssistantStreamEvent }
    case 'text.delta':
      return { type: 'text.delta', data: data as unknown as TextDeltaEvent }
    case 'text.done':
      return { type: 'text.done', data: data as unknown as TextDeltaEvent }
    case 'reasoning.delta':
      return { type: 'reasoning.delta', data: data as unknown as TextDeltaEvent }
    case 'tool_call.delta':
      return { type: 'tool_call.delta', data: data as unknown as ToolCallDeltaEvent }
    case 'tool_call.done':
      return { type: 'tool_call.done', data: data as unknown as ToolCallDoneEvent }
    case 'tool.start':
      return { type: 'tool.start', data: data as unknown as ToolStartEvent }
    case 'tool.approval_required':
      return {
        type: 'tool.approval_required',
        data: data as unknown as ToolApprovalRequiredEvent,
      }
    case 'tool.human_input_required':
      return {
        type: 'tool.human_input_required',
        data: data as unknown as ToolHumanInputRequiredEvent,
      }
    case 'tool_result':
      return { type: 'tool_result', data: data as unknown as ToolResultEvent }
    case 'citation':
      return { type: 'citation', data: data as unknown as CitationEvent }
    case 'usage':
      return { type: 'usage', data: data as unknown as UsageEvent }
    case 'error':
      return { type: 'error', data: data as unknown as ErrorEvent }
    case 'done':
      return { type: 'done', data: data as unknown as DoneEvent }
    case 'memory.updated':
      return { type: 'memory.updated', data: data as unknown as MemoryUpdatedEvent }
    default:
      return { type: 'unknown', data: { event: frame.event, raw: payload } }
  }
}

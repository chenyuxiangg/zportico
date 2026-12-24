/**
 * 对话流：fetch + ReadableStream 自行解析 SSE。
 *
 * 不用 EventSource 的原因：要 POST、要自定义请求头、要能中止。
 * 断线后带 Last-Event-ID 与 resume 请求体重连一次。
 */

import { CHAT_PROTOCOL } from '../lib/protocol'
import { APP_VERSION } from '../lib/version'
import { ApiError, readErrorBody } from './client'
import { SSEParser, type SSEFrame } from './sse'
import type { ChatStreamRequest } from './types'

/** 一次生成的可续传状态。 */
export interface StreamCursor {
  lastEventId?: string
  generationId?: string
}

/** 一次连接的结果。 */
export interface StreamChatResult {
  /** 是否收到过 done 事件。 */
  completed: boolean
  /** 是否发生过续传。 */
  resumed: boolean
}

export interface StreamChatOptions {
  body: ChatStreamRequest
  signal: AbortSignal
  /** 续传游标，会在调用过程中被更新。 */
  cursor: StreamCursor
  onFrame: (frame: SSEFrame) => void
}

function isAbortError(err: unknown): boolean {
  return err instanceof DOMException ? err.name === 'AbortError' : false
}

/** 建立一次连接并读完整个流。 */
async function streamOnce(opts: StreamChatOptions): Promise<StreamChatResult> {
  const headers: Record<string, string> = { 'content-type': 'application/json' }
  if (opts.cursor.lastEventId) headers['last-event-id'] = opts.cursor.lastEventId

  // 带上页面构建号与对话协议版本：网关用它把「旧页面」与「坏请求」分开
  // （见 web/src/lib/protocol.ts）。body 里已有的值以本次为准——重连也是同一代页面。
  const payload: ChatStreamRequest = {
    ...opts.body,
    client_build: APP_VERSION,
    client_protocol: CHAT_PROTOCOL,
  }
  const res = await fetch('/api/v1/chat/stream', {
    method: 'POST',
    headers,
    body: JSON.stringify(payload),
    signal: opts.signal,
  })

  if (!res.ok) {
    const body = await readErrorBody(res)
    const detail = body?.error
    throw new ApiError(detail?.message || `对话流请求失败（HTTP ${res.status}）`, {
      code: detail?.code ?? 'http_error',
      requestId: detail?.request_id,
      status: res.status,
      retryable: res.status >= 500 || res.status === 429,
      details: detail?.details,
    })
  }
  if (!res.body) {
    throw new ApiError('对话流没有返回可读内容', { code: 'empty_body', retryable: true })
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  const parser = new SSEParser()
  let completed = false

  const handle = (frame: SSEFrame) => {
    if (frame.id) opts.cursor.lastEventId = frame.id
    if (frame.event === 'session.started') {
      try {
        const payload = JSON.parse(frame.data) as { generation_id?: string }
        if (payload?.generation_id) opts.cursor.generationId = payload.generation_id
      } catch {
        /* generation_id 是可选的，解析失败就当没有 */
      }
    }
    if (frame.event === 'done') completed = true
    opts.onFrame(frame)
  }

  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      const chunk = decoder.decode(value, { stream: true })
      for (const frame of parser.push(chunk)) handle(frame)
    }
    const tail = decoder.decode()
    if (tail) for (const frame of parser.push(tail)) handle(frame)
    for (const frame of parser.flush()) handle(frame)
  } finally {
    void reader.cancel().catch(() => undefined)
  }

  return { completed, resumed: false }
}

/**
 * 建立连接；中途断线时带 Last-Event-ID 与 resume 请求体自动重连一次。
 *
 * 重连也失败就把异常抛给调用方，由界面提示重新生成。
 */
export async function streamChatWithResume(opts: StreamChatOptions): Promise<StreamChatResult> {
  try {
    return await streamOnce(opts)
  } catch (err) {
    if (opts.signal.aborted || isAbortError(err)) throw err
    // 网关明确拒绝（4xx：页面太旧、参数非法、没权限…）时重发只会再被拒一次，
    // 还会在服务端留下两条一模一样的失败记录——线上就出现过同秒两条 400。
    // 只有网络中断（非 ApiError）与 5xx/429 才值得带 resume 续传。
    if (err instanceof ApiError && !err.retryable) throw err
    const body: ChatStreamRequest = {
      ...opts.body,
      resume: true,
      generation_id: opts.cursor.generationId,
      metadata: { ...(opts.body.metadata ?? {}), generation_id: opts.cursor.generationId },
    }
    const resumed = await streamOnce({ ...opts, body })
    return { ...resumed, resumed: true }
  }
}

/**
 * 会话同步流：`GET /sessions/{id}/stream?after=<stream_seq>`。
 *
 * 与 `stream.ts` 的区别：那是「发起一轮生成」的 POST 通道，这是**任意设备**都能
 * 订阅的会话日志通道（多端同步）。两者用同一套 SSE 帧格式与解析器。
 */

import { SSEParser, type SSEFrame } from './sse'

export interface SessionStreamOptions {
  sessionId: string
  /** 从该 stream_seq 之后开始；0 表示从头（历史很多时先由消息接口补齐再接入）。 */
  after: number
  signal: AbortSignal
  onFrame: (frame: SSEFrame) => void
  /** 连接断开（非主动中止）后重试前的回调，用于退避与提示。 */
  onRetry?: (attempt: number) => void
  /** 只推这些事件类型（逗号分隔），不传则由服务端默认。 */
  types?: string[]
}

const MAX_BACKOFF_MS = 30_000

/** 一次性把 (after, until] 之间的积压读回来（后台补齐用）：不重连，越过 until 就收连接。 */
export async function fetchSessionBacklog(opts: {
  sessionId: string
  /** 从该 stream_seq 之后开始。 */
  after: number
  /** 读到该 stream_seq 为止（含）。 */
  until: number
  signal: AbortSignal
  onFrame: (frame: SSEFrame) => void
}): Promise<void> {
  const params = new URLSearchParams({ after: String(opts.after), once: 'true' })
  const res = await fetch(`/api/v1/sessions/${encodeURIComponent(opts.sessionId)}/stream?${params}`, {
    headers: { accept: 'text/event-stream' },
    signal: opts.signal,
  })
  if (!res.ok || !res.body) throw new Error(`补齐积压失败（HTTP ${res.status}）`)
  const parser = new SSEParser()
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      for (const frame of parser.push(decoder.decode(value, { stream: true }))) {
        const id = Number(frame.id)
        // 越过补齐区间：后面的帧由实时订阅负责，这里主动收掉连接，别白拉一遍。
        if (Number.isFinite(id) && id > opts.until) return
        opts.onFrame(frame)
      }
    }
    for (const frame of parser.flush()) {
      const id = Number(frame.id)
      if (Number.isFinite(id) && id > opts.until) return
      opts.onFrame(frame)
    }
  } finally {
    await reader.cancel().catch(() => undefined)
  }
}

/** 订阅到中止为止；断线自动重连并带上最新游标。 */
export async function subscribeSession(opts: SessionStreamOptions): Promise<void> {
  let attempt = 0
  while (!opts.signal.aborted) {
    const cursor = opts.after
    const params = new URLSearchParams({ after: String(cursor) })
    if (opts.types?.length) params.set('types', opts.types.join(','))
    try {
      const res = await fetch(`/api/v1/sessions/${encodeURIComponent(opts.sessionId)}/stream?${params}`, {
        headers: { accept: 'text/event-stream' },
        signal: opts.signal,
      })
      if (!res.ok || !res.body) throw new Error(`同步流连接失败（HTTP ${res.status}）`)
      attempt = 0
      const parser = new SSEParser()
      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      while (!opts.signal.aborted) {
        const { done, value } = await reader.read()
        if (done) break
        for (const frame of parser.push(decoder.decode(value, { stream: true }))) {
          const id = Number(frame.id)
          if (Number.isFinite(id) && id > opts.after) opts.after = id
          opts.onFrame(frame)
        }
      }
      parser.flush()
    } catch (err) {
      if (opts.signal.aborted) return
      if (err instanceof DOMException && err.name === 'AbortError') return
      attempt += 1
      opts.onRetry?.(attempt)
    }
    if (opts.signal.aborted) return
    const wait = Math.min(MAX_BACKOFF_MS, 1000 * 2 ** Math.min(attempt, 5))
    await new Promise((resolve) => setTimeout(resolve, wait))
  }
}

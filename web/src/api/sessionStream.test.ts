import { afterEach, describe, expect, it, vi } from 'vitest'

import { fetchSessionBacklog } from './sessionStream'

function sseResponse(body: string): Response {
  return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } })
}

function frame(id: number, event: string, data: unknown): string {
  return `id: ${id}\nevent: ${event}\ndata: ${JSON.stringify(data)}\n\n`
}

describe('后台补齐会话积压', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('只读到 until 为止，越过就收连接（后面的帧由实时订阅负责）', async () => {
    const body =
      frame(11, 'start', { request_id: 'req_a' }) +
      frame(12, 'usage', { input_tokens: 1 }) +
      frame(13, 'end', { finish_reason: 'stop' })
    const fetchMock = vi.fn(async (_input: RequestInfo | URL) => sseResponse(body))
    vi.stubGlobal('fetch', fetchMock)
    const seen: number[] = []
    await fetchSessionBacklog({
      sessionId: 'sess_1',
      after: 10,
      until: 12,
      signal: new AbortController().signal,
      onFrame: (item) => seen.push(Number(item.id)),
    })
    expect(seen).toEqual([11, 12])
    const url = String(fetchMock.mock.calls[0]?.[0])
    expect(url).toContain('after=10')
    expect(url).toContain('once=true')
  })

  it('区间内的帧全部交给调用方', async () => {
    const body = frame(1, 'start', {}) + frame(2, 'tool.start', {}) + frame(3, 'tool_result', {})
    vi.stubGlobal('fetch', vi.fn(async () => sseResponse(body)))
    const seen: string[] = []
    await fetchSessionBacklog({
      sessionId: 'sess_1',
      after: 0,
      until: 99,
      signal: new AbortController().signal,
      onFrame: (item) => seen.push(item.event),
    })
    expect(seen).toEqual(['start', 'tool.start', 'tool_result'])
  })

  it('服务端拒绝（409 落后太多）要抛出来，调用方据此只留最近一段', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 409 })))
    await expect(
      fetchSessionBacklog({
        sessionId: 'sess_1',
        after: 0,
        until: 5,
        signal: new AbortController().signal,
        onFrame: () => undefined,
      }),
    ).rejects.toThrow(/409/)
  })
})

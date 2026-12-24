import { afterEach, describe, expect, it, vi } from 'vitest'

import { CHAT_PROTOCOL } from '../lib/protocol'
import { APP_VERSION } from '../lib/version'
import { ApiError } from './client'
import { streamChatWithResume, type StreamChatOptions } from './stream'

function sseDone(): Response {
  return new Response('event: done\ndata: {}\n\n', {
    status: 200,
    headers: { 'content-type': 'text/event-stream' },
  })
}

function errorResponse(status: number, code: string, message = '失败了'): Response {
  return new Response(JSON.stringify({ error: { code, message, request_id: 'req_test' } }), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

function chatOptions(): StreamChatOptions {
  return {
    body: {
      session_id: 'sess_test',
      items: [
        {
          type: 'message',
          role: 'user',
          content: [{ type: 'text', text: '你好' }],
        },
      ],
    },
    signal: new AbortController().signal,
    cursor: {},
    onFrame: () => undefined,
  }
}

function requestPayload(fetchMock: ReturnType<typeof vi.fn>, index = 0): Record<string, unknown> {
  const init = fetchMock.mock.calls[index]?.[1] as RequestInit
  return JSON.parse(String(init.body)) as Record<string, unknown>
}

describe('对话流：协议握手与续传边界', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('每次请求都带上页面构建号与对话协议版本', async () => {
    const fetchMock = vi.fn(async () => sseDone())
    vi.stubGlobal('fetch', fetchMock)

    await streamChatWithResume(chatOptions())

    const payload = requestPayload(fetchMock)
    expect(payload.client_build).toBe(APP_VERSION)
    expect(payload.client_protocol).toBe(CHAT_PROTOCOL)
    expect(payload.session_id).toBe('sess_test')
  })

  it('client_outdated：只发一次，不自动续传', async () => {
    const fetchMock = vi.fn(async () => errorResponse(409, 'client_outdated', '请刷新页面'))
    vi.stubGlobal('fetch', fetchMock)

    const error = await streamChatWithResume(chatOptions()).catch((err: unknown) => err)

    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).code).toBe('client_outdated')
    expect((error as ApiError).retryable).toBe(false)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('普通 4xx：同样不自动续传', async () => {
    const fetchMock = vi.fn(async () => errorResponse(400, 'invalid_request'))
    vi.stubGlobal('fetch', fetchMock)

    await expect(streamChatWithResume(chatOptions())).rejects.toBeInstanceOf(ApiError)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('5xx：带 resume 重连一次', async () => {
    const fetchMock = vi
      .fn<() => Promise<Response>>()
      .mockResolvedValueOnce(errorResponse(500, 'internal_error'))
      .mockResolvedValueOnce(sseDone())
    vi.stubGlobal('fetch', fetchMock)

    const result = await streamChatWithResume(chatOptions())

    expect(result.resumed).toBe(true)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(requestPayload(fetchMock, 1).resume).toBe(true)
  })

  it('网络中断（非 ApiError）：仍然续传一次', async () => {
    const fetchMock = vi
      .fn<() => Promise<Response>>()
      .mockRejectedValueOnce(new TypeError('network down'))
      .mockResolvedValueOnce(sseDone())
    vi.stubGlobal('fetch', fetchMock)

    const result = await streamChatWithResume(chatOptions())

    expect(result.resumed).toBe(true)
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })
})

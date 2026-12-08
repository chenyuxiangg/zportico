import { afterEach, describe, expect, it, vi } from 'vitest'

import { api } from './client'

function stubFetch(body: unknown, ok = true) {
  const fetchMock = vi.fn(async () => ({
    ok,
    status: ok ? 200 : 500,
    json: async () => body,
  }))
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

describe('重载接口', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('重读模型注册表走 POST /models/reload', async () => {
    const payload = { aliases: {}, routing: {} }
    const fetchMock = stubFetch(payload)

    const result = await api.reloadModels()

    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/v1/models/reload')
    expect(init.method).toBe('POST')
    expect(result).toEqual(payload)
  })

  it('重载插件走 POST /plugins/{id}/reload', async () => {
    const fetchMock = stubFetch({ id: 'llm.litellm', state: 'active' })

    const info = await api.reloadPlugin('llm.litellm')

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/v1/plugins/llm.litellm/reload')
    expect(init.method).toBe('POST')
    expect(info.state).toBe('active')
  })

  it('网关报错时抛出可读的错误', async () => {
    stubFetch({ error: { code: 'conflict', message: '插件重载失败' } }, false)

    await expect(api.reloadPlugin('llm.litellm')).rejects.toThrow('插件重载失败')
  })
})

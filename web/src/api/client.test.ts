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

describe('价目表接口', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('读合并后的价目表走 GET /pricing', async () => {
    const payload = { price_version: 'v', version: 'v', rows: [], unpriced: [], effective: {} }
    const fetchMock = stubFetch(payload)

    const body = await api.pricing()

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/v1/pricing')
    expect(init?.method ?? 'GET').toBe('GET')
    expect(body).toEqual(payload)
  })

  it('写价目表走 PUT /pricing，版本号一起提交', async () => {
    const fetchMock = stubFetch({ write: { path: 'p', backup: null, changed: true } })

    await api.putPricing({
      pricing: { 'fake/x': { input: 1 } },
      version: '2026-12-25',
      tier_version: '2',
    })

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/v1/pricing')
    expect(init.method).toBe('PUT')
    expect(JSON.parse(String(init.body))).toEqual({
      pricing: { 'fake/x': { input: 1 } },
      version: '2026-12-25',
      tier_version: '2',
    })
  })

  it('重算默认 dry-run：不传 body 也要带 dry_run=true 的语义（服务端缺省）', async () => {
    const fetchMock = stubFetch({ scanned: 0, written: 0 })

    await api.repriceUsage()

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/v1/usage/reprice')
    expect(init.method).toBe('POST')
    // body 是空对象：dry_run 的缺省由服务端负责（缺省 true），前端不擅自写死
    expect(JSON.parse(String(init.body))).toEqual({})
  })

  it('对账快照带上过滤条件（limit 走查询串）', async () => {
    const fetchMock = stubFetch({ items: [] })

    await api.usageSnapshots({ limit: 50, price_version: '2026-12-25' })

    const [url] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/v1/usage/snapshots?price_version=2026-12-25&limit=50')
  })

  it('原文预览支持 budgets（写价会冲掉注释，先给看）', async () => {
    const fetchMock = stubFetch({ path: 'p', exists: true, text: '', redacted: 0 })

    await api.settingsRaw('budgets')

    const [url] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/v1/settings/raw?file=budgets')
  })
})

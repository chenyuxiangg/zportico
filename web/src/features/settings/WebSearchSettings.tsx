import { useEffect, useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '../../api/client'
import type { SettingsWriteResponse, WebSettings } from '../../api/types'
import { Button } from '../../components/Button'

/** provider → 展示名与需要的密钥（secrets.yaml 里的名字）。 */
const PROVIDERS: { id: string; label: string; hint: string }[] = [
  { id: 'auto', label: '自动（按可用密钥挑）', hint: 'SearXNG → Tavily → DeepSeek → Brave → Serper → DuckDuckGo' },
  { id: 'tavily', label: 'Tavily', hint: '需要 tavily_api_key；结果质量最好，境外计费' },
  { id: 'deepseek', label: 'DeepSeek Search API（同 DSH）', hint: '需要 deepseek_api_key；国内延迟最低，按 DeepSeek 账号计费' },
  { id: 'serper', label: 'Serper（Google）', hint: '需要 serper_api_key；按次计费' },
  { id: 'brave', label: 'Brave Search', hint: '需要 brave_api_key' },
  { id: 'searxng', label: 'SearXNG（自建）', hint: '需要填 searxng_url；必须开 format=json 且关 limiter' },
  { id: 'duckduckgo', label: 'DuckDuckGo（免密钥兜底）', hint: '国内多数机房不可达，仅作兜底' },
]

const KEYS = [
  { provider: 'deepseek', label: 'DeepSeek API key（Search API 用）', secret: 'deepseek_api_key' },
  { provider: 'tavily', label: 'Tavily API key', secret: 'tavily_api_key' },
  { provider: 'serper', label: 'Serper API key', secret: 'serper_api_key' },
  { provider: 'brave', label: 'Brave API key', secret: 'brave_api_key' },
]

const INPUT =
  'h-8 w-full rounded-md border border-line-strong bg-surface px-2 text-13 text-ink placeholder:text-ink-3 focus:outline-none'

interface Props {
  busy: boolean
  run: (action: () => Promise<string>) => void
  describe: (result: SettingsWriteResponse) => string
  /** 把「有未保存草稿」告诉设置页，用于离开确认。 */
  onDirtyChange?: (dirty: boolean) => void
}

/**
 * 设置页「Web 搜索」：选后端、填 SearXNG 地址、写各家密钥。
 *
 * 密钥走 `PUT /settings/secrets/{name}`（写 data/secrets.yaml，0600，只写不回显），
 * 配置走 `PUT /settings/web`（写 plugins.tools.web.config 并重载 tools.web）。
 */
export function WebSearchSettings({ busy, run, describe, onDirtyChange }: Props) {
  const queryClient = useQueryClient()
  const state = useQuery({ queryKey: ['settings', 'web'], queryFn: api.getWebSettings })
  const [draft, setDraft] = useState<null | {
    provider: string
    searxngUrl: string
    deepseekBaseUrl: string
    maxResults: string
    timeout: string
  }>(null)
  const [keys, setKeys] = useState<Record<string, string>>({})

  useEffect(() => {
    if (!state.data || draft !== null) return
    setDraft({
      provider: state.data.config.search_provider,
      searxngUrl: state.data.config.searxng_url,
      deepseekBaseUrl: state.data.config.deepseek_base_url ?? '',
      maxResults: String(state.data.config.max_results),
      timeout: String(state.data.config.timeout_s),
    })
  }, [state.data, draft])

  const dirty = useMemo(() => {
    if (!state.data || !draft) return false
    const saved = state.data.config
    const normalized = (value: string) => value.trim()
    return (
      draft.provider !== saved.search_provider ||
      normalized(draft.searxngUrl) !== normalized(saved.searxng_url) ||
      normalized(draft.deepseekBaseUrl) !== normalized(saved.deepseek_base_url ?? '') ||
      Number(draft.maxResults) !== saved.max_results ||
      Number(draft.timeout) !== saved.timeout_s ||
      Object.values(keys).some((value) => normalized(value).length > 0)
    )
  }, [state.data, draft, keys])

  useEffect(() => {
    onDirtyChange?.(dirty)
  }, [dirty, onDirtyChange])

  const refresh = async () => {
    setDraft(null)
    setKeys({})
    await queryClient.invalidateQueries({ queryKey: ['settings', 'web'] })
    await queryClient.invalidateQueries({ queryKey: ['settings'] })
  }

  if (!state.data || !draft) {
    return <p className="text-13 text-ink-3">{state.isError ? '读取搜索配置失败' : '读取中…'}</p>
  }

  const effective = state.data.effective_provider
  const providerHint = PROVIDERS.find((item) => item.id === effective)?.hint ?? ''

  return (
    <section className="flex flex-col gap-4">
      <div className="rounded-[var(--radius-card)] border border-line bg-surface px-3 py-2 text-12 text-ink-2">
        当前生效：<span className="font-medium text-ink">{effective}</span>
        {providerHint ? <span className="text-ink-3"> · {providerHint}</span> : null}
        {effective === 'duckduckgo' ? (
          <p className="mt-1 text-12 text-warn">
            没有可用密钥时会退回 DuckDuckGo；国内机房通常不可达，建议配置下面任一密钥。
          </p>
        ) : null}
      </div>

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <label className="flex flex-col gap-1 text-12 text-ink-3">
          搜索后端
          <select
            value={draft.provider}
            onChange={(event) => setDraft({ ...draft, provider: event.target.value })}
            className={INPUT}
          >
            {PROVIDERS.map((item) => (
              <option key={item.id} value={item.id}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-12 text-ink-3">
          SearXNG 地址（选 searxng 或自动时用）
          <input
            value={draft.searxngUrl}
            onChange={(event) => setDraft({ ...draft, searxngUrl: event.target.value })}
            placeholder="http://127.0.0.1:8888"
            className={`${INPUT} font-mono`}
          />
        </label>
        <label className="flex flex-col gap-1 text-12 text-ink-3">
          DeepSeek Search 基址（留空用官方 /v1/tools）
          <input
            value={draft.deepseekBaseUrl}
            onChange={(event) => setDraft({ ...draft, deepseekBaseUrl: event.target.value })}
            placeholder="https://api.deepseek.com/v1/tools"
            className={`${INPUT} font-mono`}
          />
        </label>
        <label className="flex flex-col gap-1 text-12 text-ink-3">
          每次返回结果数（1–20）
          <input
            value={draft.maxResults}
            onChange={(event) => setDraft({ ...draft, maxResults: event.target.value })}
            inputMode="numeric"
            className={INPUT}
          />
        </label>
        <label className="flex flex-col gap-1 text-12 text-ink-3">
          请求超时（秒，1–120）
          <input
            value={draft.timeout}
            onChange={(event) => setDraft({ ...draft, timeout: event.target.value })}
            inputMode="decimal"
            className={INPUT}
          />
        </label>
      </div>

      <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
        {KEYS.map((item) => (
          <div
            key={item.secret}
            className="grid grid-cols-1 items-end gap-2 border-b border-line px-3 py-2 last:border-b-0 sm:grid-cols-[1fr_1.4fr_auto]"
          >
            <div className="min-w-0">
              <p className="text-13 text-ink">{item.label}</p>
              <p className="truncate font-mono text-12 text-ink-3">
                {item.secret} · {state.data.key_configured[item.provider] ? '已配置' : '未配置'}
              </p>
            </div>
            <input
              type="password"
              value={keys[item.secret] ?? ''}
              onChange={(event) => setKeys({ ...keys, [item.secret]: event.target.value })}
              placeholder="粘贴密钥，写入 data/secrets.yaml"
              className={`${INPUT} font-mono`}
            />
            <Button
              size="sm"
              disabled={busy || !(keys[item.secret] ?? '').trim()}
              onClick={() =>
                run(async () => {
                  const value = (keys[item.secret] ?? '').trim()
                  const result = await api.putSecret(item.secret, value)
                  setKeys({ ...keys, [item.secret]: '' })
                  await refresh()
                  return `${item.label} ${describe(result)}`
                })
              }
            >
              保存密钥
            </Button>
          </div>
        ))}
      </div>

      <div className="flex items-center gap-2">
        <Button
          variant="primary"
          size="sm"
          disabled={busy}
          onClick={() =>
            run(async () => {
              const result = await api.putWebSettings({
                ...state.data!.config,
                search_provider: draft.provider as WebSettings['config']['search_provider'],
                searxng_url: draft.searxngUrl.trim(),
                deepseek_base_url: draft.deepseekBaseUrl.trim(),
                max_results: Number(draft.maxResults),
                timeout_s: Number(draft.timeout),
              })
              await refresh()
              return describe(result)
            })
          }
        >
          保存并重载 tools.web
        </Button>
        <span className="text-12 text-ink-3">保存后下一次搜索立即生效，不需要重启网关。</span>
      </div>
    </section>
  )
}

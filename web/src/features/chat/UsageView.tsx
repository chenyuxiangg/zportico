import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'

import { api } from '../../api/client'
import { formatCost, formatTokens } from '../../lib/format'
import { contextPercent } from './usageContext'

interface UsageViewProps {
  sessionId: string | null
  /** 当前模型（别名或 provider/model）：用于把输入 token 换算成上下文占用。 */
  model?: string | null
}

/** 用量（v2）：会话总计 + 每 turn 一行（token / 费用 / step 数）。 */
export function UsageView({ sessionId, model }: UsageViewProps) {
  const catalogQuery = useQuery({
    queryKey: ['catalog'],
    queryFn: api.catalog,
    staleTime: 60_000,
    retry: false,
  })
  const modelsQuery = useQuery({
    queryKey: ['models'],
    queryFn: api.models,
    staleTime: 60_000,
    retry: false,
  })
  // 窗口大小：先看 models.yaml 里这份部署声明的 caps.context_window（任何模型都能配），
  // 再看动态目录（只对目录认识的型号有效）。
  const contextWindow = useMemo(() => {
    if (!model) return null
    for (const deployment of modelsQuery.data?.aliases?.[model] ?? []) {
      const window = deployment.caps?.context_window
      if (typeof window === 'number' && window > 0) return window
      const configured = modelsQuery.data?.context_windows?.[
        `${deployment.provider}/${deployment.model}`
      ]
      if (typeof configured === 'number' && configured > 0) return configured
    }
    for (const vendor of catalogQuery.data?.vendors ?? []) {
      for (const item of vendor.models ?? []) {
        if (item.id === model || `${vendor.provider}/${item.id}` === model) {
          return item.context_window ?? null
        }
      }
    }
    // 直连 provider/model（不在别名里）也能用顶层配置
    const direct = modelsQuery.data?.context_windows?.[model]
    if (typeof direct === 'number' && direct > 0) return direct
    return null
  }, [catalogQuery.data, modelsQuery.data, model])
  const usageQuery = useQuery({
    queryKey: ['usage-turns', sessionId],
    queryFn: () => api.usageTurns(sessionId ?? ''),
    enabled: Boolean(sessionId),
    retry: false,
  })
  // 上下文占用：取最近一轮**最后一次上游调用**的 prompt token。
  // 不能用这一轮的 input_tokens 合计——工具循环里每圈都会把整段历史重发一次，
  // 求和会得出「1200%」这种没有意义的数字（线上真实案例）。
  const lastContext = useMemo(() => {
    const items = usageQuery.data?.items ?? []
    if (!items.length) return null
    const value = items[items.length - 1].context_input_tokens
    return typeof value === 'number' && value > 0 ? value : null
  }, [usageQuery.data])
  const contextInfo = useMemo(
    () => contextPercent(lastContext, contextWindow),
    [lastContext, contextWindow],
  )

  if (!sessionId) {
    return <p className="flex flex-1 items-center justify-center text-13 text-ink-3">先选一个会话。</p>
  }
  if (usageQuery.isLoading) {
    return <p className="flex flex-1 items-center justify-center text-13 text-ink-3">正在读取用量…</p>
  }
  if (usageQuery.isError) {
    return (
      <p className="flex flex-1 items-center justify-center text-13 text-bad">
        {usageQuery.error instanceof Error ? usageQuery.error.message : '读取用量失败'}
      </p>
    )
  }
  const items = usageQuery.data?.items ?? []
  const totals = usageQuery.data?.totals
  const unpriced = Number(totals?.unpriced_requests ?? 0)

  if (items.length === 0) {
    return (
      <p className="flex flex-1 items-center justify-center text-13 text-ink-3">
        这个会话还没有计量数据。
      </p>
    )
  }

  return (
    <div
      data-testid="usage-scroll"
      className="mx-auto flex w-full max-w-3xl min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain px-5 py-5 pb-[max(20px,env(safe-area-inset-bottom))] [&>*]:shrink-0"
    >
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <StatCell label="输入" value={formatTokens(totals?.input_tokens)} />
        <StatCell label="输出" value={formatTokens(totals?.output_tokens)} />
        <StatCell label="缓存读" value={formatTokens(totals?.cached_tokens)} />
        <StatCell label="费用" value={formatCost(totals?.cost_usd, totals?.currency)} />
      </div>

      {unpriced > 0 ? (
        <p className="rounded-[var(--radius-card)] border border-line bg-surface-2 px-3 py-2 text-12 text-ink-3">
          {unpriced} 次调用没有配置价目，金额只统计了已计价的部分。
        </p>
      ) : null}

      {contextInfo.available ? (
        <div className="flex items-center gap-3 rounded-[var(--radius-card)] border border-line bg-surface px-3 py-2">
          <ContextRing ratio={contextInfo.display / 100} />
          <div className="min-w-0">
            <p className="tnum text-13 text-ink">最近一轮上下文 {contextInfo.display}%</p>
            <p className="tnum text-12 text-ink-3">
              {formatTokens(lastContext ?? 0)} / {formatTokens(contextWindow ?? 0)} tokens
            </p>
          </div>
        </div>
      ) : null}

      <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
        <div className="flex items-center gap-2 border-b border-line bg-surface-2 px-3 py-1.5 text-12 text-ink-3">
          <span>每 turn</span>
          <span className="ml-auto">用量</span>
        </div>
        {items.map((item, index) => (
          <div
            key={item.turn_id}
            className="flex items-center gap-2 border-b border-line px-3 py-1.5 text-13 last:border-b-0"
          >
            <span className="shrink-0 text-ink-2">Turn {index + 1}</span>
            <span className="tnum min-w-0 flex-1 truncate text-right text-12 text-ink-3">
              {item.steps} step · {formatTokens(item.input_tokens)} in ·{' '}
              {formatTokens(item.output_tokens)} out
            </span>
            <span className="tnum w-16 shrink-0 text-right text-12 text-ink-2">
              {formatCost(item.cost_usd, totals?.currency)}
            </span>
          </div>
        ))}
      </div>

      <p className="tnum text-center text-12 text-ink-3">
        会话总计 · {formatCost(totals?.cost_usd, totals?.currency)} · {totals?.turns ?? 0} 轮
      </p>
    </div>
  )
}

function ContextRing({ ratio }: { ratio: number }) {
  const percent = Math.max(0, Math.min(1, ratio))
  return (
    <span
      className="relative h-10 w-10 shrink-0 rounded-full"
      style={{
        background: `conic-gradient(var(--ade-accent) ${percent * 360}deg, var(--ade-line) 0deg)`,
      }}
      aria-hidden="true"
    >
      <span className="absolute inset-[4px] rounded-full bg-surface" />
    </span>
  )
}

function StatCell({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-[var(--radius-card)] border border-line bg-surface px-3 py-2">
      <div className="text-12 text-ink-3">{label}</div>
      <div className="tnum text-17 font-semibold text-ink">{value}</div>
    </div>
  )
}

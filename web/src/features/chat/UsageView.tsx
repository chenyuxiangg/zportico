import { useMemo } from 'react'

import type { Message } from '../../api/types'
import { formatCost, formatTokens, formatUsage } from '../../lib/format'

interface UsageViewProps {
  messages: Message[]
}

/** 用量（v2 最小版）：会话总计 + 每条有计量的消息。M4 补每 turn 口径与上下文环。 */
export function UsageView({ messages }: UsageViewProps) {
  const rows = useMemo(() => messages.filter((message) => message.usage), [messages])
  const totals = useMemo(
    () =>
      rows.reduce(
        (acc, message) => {
          const usage = message.usage!
          return {
            input: acc.input + (usage.input_tokens ?? 0),
            output: acc.output + (usage.output_tokens ?? 0),
            cached: acc.cached + (usage.cached_tokens ?? 0),
            cost: acc.cost + (usage.cost_usd ?? 0),
            requests: acc.requests + 1,
          }
        },
        { input: 0, output: 0, cached: 0, cost: 0, requests: 0 },
      ),
    [rows],
  )

  if (rows.length === 0) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <p className="text-13 text-ink-3">这个会话还没有计量数据。</p>
      </div>
    )
  }

  return (
    <div className="mx-auto flex w-full max-w-3xl flex-1 flex-col gap-4 overflow-y-auto px-5 py-5">
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <StatCell label="输入" value={formatTokens(totals.input)} />
        <StatCell label="输出" value={formatTokens(totals.output)} />
        <StatCell label="缓存读" value={formatTokens(totals.cached)} />
        <StatCell label="费用" value={formatCost(totals.cost)} />
      </div>

      <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
        <div className="flex items-center gap-2 border-b border-line bg-surface-2 px-3 py-1.5 text-[11px] text-ink-3">
          <span>消息</span>
          <span className="ml-auto">用量</span>
        </div>
        {rows.map((message, index) => (
          <div key={message.id} className="flex items-center gap-2 border-b border-line px-3 py-1.5 text-13 last:border-b-0">
            <span className="truncate text-ink-2">
              #{index + 1} · {message.role === 'assistant' ? '助手' : message.role}
            </span>
            <span className="tnum ml-auto shrink-0 text-[11.5px] text-ink-3">
              {formatUsage(message.usage)}
            </span>
          </div>
        ))}
      </div>

      <p className="tnum text-center text-[11px] text-ink-3">
        会话总计 · {formatCost(totals.cost)} · {totals.requests} 次请求
      </p>
    </div>
  )
}

function StatCell({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-[var(--radius-card)] border border-line bg-surface px-3 py-2">
      <div className="text-[11px] text-ink-3">{label}</div>
      <div className="tnum text-17 font-semibold text-ink">{value}</div>
    </div>
  )
}

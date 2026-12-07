import type { Usage } from '../../api/types'
import { formatCost, formatTokens } from '../../lib/format'

interface UsageBadgeProps {
  usage: Usage | null | undefined
}

/** 消息底部的 token 与成本。 */
export function UsageBadge({ usage }: UsageBadgeProps) {
  if (!usage) return null
  const input = formatTokens(usage.input_tokens)
  const output = formatTokens(usage.output_tokens)
  const cost = formatCost(usage.cost_usd)
  return (
    <p className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-400">
      <span>输入 {input}</span>
      <span>输出 {output}</span>
      {usage.reasoning_tokens ? <span>推理 {formatTokens(usage.reasoning_tokens)}</span> : null}
      {usage.cached_tokens ? <span>缓存 {formatTokens(usage.cached_tokens)}</span> : null}
      <span className="font-medium text-slate-500">{cost}</span>
    </p>
  )
}

import type { Usage } from '../api/types'

/** 币种符号；未知币种不猜，空串（数字仍然可读）。 */
const CURRENCY_SYMBOLS: Record<string, string> = { USD: '$', CNY: '¥', EUR: '€' }

export function currencySymbol(currency: string | undefined): string {
  if (!currency) return '$'
  return CURRENCY_SYMBOLS[currency.toUpperCase()] ?? ''
}

/** token 数：千以上用 k 缩写。 */
export function formatTokens(value: number | undefined): string {
  if (!value) return '0'
  if (value >= 1000) return `${(value / 1000).toFixed(value >= 10_000 ? 0 : 1)}k`
  return String(value)
}

/** 成本：带币种符号；小于 1 分钱时保留 4 位小数。 */
export function formatCost(value: number | null | undefined, currency?: string): string {
  if (value === undefined || value === null) return '—'
  const symbol = currencySymbol(currency)
  if (value === 0) return `${symbol}0.00`
  if (value < 0.01) return `${symbol}${value.toFixed(4)}`
  return `${symbol}${value.toFixed(2)}`
}

/** 计量条上的完整文案。 */
export function formatUsage(usage: Usage | null | undefined): string {
  if (!usage) return ''
  const parts = [
    `输入 ${formatTokens(usage.input_tokens)}`,
    `输出 ${formatTokens(usage.output_tokens)}`,
  ]
  if (usage.reasoning_tokens) parts.push(`推理 ${formatTokens(usage.reasoning_tokens)}`)
  if (usage.cached_tokens) parts.push(`缓存 ${formatTokens(usage.cached_tokens)}`)
  parts.push(formatCost(usage.cost_usd, usage.cost_currency))
  return parts.join(' · ')
}

/** 文件大小：B / KB / MB，一位小数（KB 以下取整）。 */
export function formatBytes(value: number | undefined | null): string {
  if (value === undefined || value === null || Number.isNaN(value)) return '—'
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  return `${(value / (1024 * 1024)).toFixed(1)} MB`
}

/** 相对时间：刚刚 / N 分钟前 / 昨天 / 日期。 */
export function formatTime(value: string | undefined): string {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  const diff = Date.now() - date.getTime()
  const minute = 60_000
  if (diff < minute) return '刚刚'
  if (diff < 60 * minute) return `${Math.floor(diff / minute)} 分钟前`
  if (diff < 24 * 60 * minute) return `${Math.floor(diff / (60 * minute))} 小时前`
  if (diff < 48 * 60 * minute) return '昨天'
  return date.toLocaleDateString('zh-CN')
}

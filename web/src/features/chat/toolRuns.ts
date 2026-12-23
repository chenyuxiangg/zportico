import type { Message, ToolFailure } from '../../api/types'
import { callIdOf, pairToolResults } from './toolItems'
import { messageText } from './MessageBubble'
import { readToolFailure } from './toolFailure'

/** 一轮里一次工具调用的展示数据（消息与流式状态共用的中间形状）。 */
export interface ToolRun {
  callId: string
  name: string
  arguments: string
  output?: string
  status?: string
  meta?: Record<string, unknown>
  error?: ToolFailure
}

function safeStringify(value: unknown): string {
  if (value === undefined || value === null) return ''
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value)
  } catch {
    return String(value)
  }
}

/**
 * 把消息里的 function_call / function_call_output 配成「一轮的工具清单」。
 *
 * 对话正文默认只展示结果，工具过程收进每轮底部的折叠摘要；这个函数只做
 * 数据整理，不碰 React，便于单测。
 */
export function collectToolRuns(messages: Message[]): Map<string, ToolRun[]> {
  const { outputs } = pairToolResults(messages)
  const byTurn = new Map<string, ToolRun[]>()
  for (const message of messages) {
    if (message.item_type !== 'function_call') continue
    const turnId = message.turn_id ?? ''
    const callId = callIdOf(message)
    const meta = message.meta ?? {}
    const result = outputs.get(callId)
    const resultMeta = result?.meta ?? {}
    const vendor = resultMeta.vendor as Record<string, unknown> | undefined
    const vendorMeta = (vendor?.meta ?? {}) as Record<string, unknown>
    const run: ToolRun = {
      callId,
      name: String(meta.name ?? resultMeta.name ?? '工具'),
      arguments: safeStringify(meta.arguments),
      output: result ? messageText(result) : undefined,
      status: result ? String(vendor?.status ?? 'ok') : 'pending',
      meta: { ...(meta.meta as Record<string, unknown> | undefined), ...vendorMeta },
      error: readToolFailure(vendor) ?? undefined,
    }
    const list = byTurn.get(turnId) ?? []
    list.push(run)
    byTurn.set(turnId, list)
  }
  return byTurn
}

/** 一次工具调用是否失败（用于摘要里的失败计数）。 */
export function isFailedRun(run: ToolRun): boolean {
  if (run.error) return true
  return ['error', 'invalid', 'denied', 'timeout'].includes(run.status ?? '')
}

/** 汇总耗时（毫秒）；没有 duration 的返回 null。 */
export function totalDurationMs(runs: ToolRun[]): number | null {
  let total = 0
  let seen = false
  for (const run of runs) {
    const value = run.meta?.duration_ms
    if (typeof value === 'number' && Number.isFinite(value)) {
      total += value
      seen = true
    }
  }
  return seen ? total : null
}

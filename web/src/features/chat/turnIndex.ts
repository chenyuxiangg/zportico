/**
 * 轮次索引：把一次会话的消息折成「第 1 轮 … 第 N 轮」的可寻址列表。
 *
 * 为什么要单独一层：对话界面按 `turn_id` 分组，但分组本身不够——轮次导航
 * （顶栏计数器、上一轮/下一轮、右缘轨道、与轨迹联动）都要能回答三个问题：
 * 这一轮是第几轮、从哪条消息开始、叫什么。
 *
 * 数据来源只有 `messages`（`turn_id` 与 `session_events.turn_id` 同源，
 * 见迁移 004）；耗时 / step / token 在事件流里，由 P2 的索引端点补，不在这里算。
 */

import type { Message } from '../../api/types'

/** 轮次摘要的截断长度（中文按字算）。 */
export const SUMMARY_LIMIT = 40

/** 一轮在对话里的索引条目。 */
export interface TurnEntry {
  turnId: string
  /** 第几轮，1 起；与界面上「第 N 轮」的 N 一致。 */
  index: number
  /** 这一轮第一条消息的 id（没有消息时为空，例如刚开始生成的轮）。 */
  anchorMessageId: string | null
  /** 用户这一轮说的话，截断后的摘要；没有用户消息时为空串。 */
  firstUserText: string
  createdAt: string
  /** completed / failed / stopped / streaming；来自消息状态或流式状态。 */
  status: string
  /** 这一轮正在生成。 */
  live: boolean
}

/** 消息里可显示的文字（拼起所有 text 片段，压平空白）。 */
export function messagePlainText(message: Message): string {
  return message.content
    .filter((part) => part.type === 'text')
    .map((part) => part.text ?? '')
    .join('')
    .replace(/\s+/g, ' ')
    .trim()
}

/** 按字符截断并补省略号。 */
export function summarize(text: string, limit: number = SUMMARY_LIMIT): string {
  const chars = Array.from(text)
  if (chars.length <= limit) return text
  return `${chars.slice(0, limit).join('').trimEnd()}…`
}

/** 流式状态 → 轮次状态。 */
const LIVE_STATUS: Record<string, string> = {
  streaming: 'streaming',
  done: 'completed',
  error: 'failed',
  stopped: 'stopped',
}

export interface BuildTurnIndexOptions {
  /** 正在生成的轮次 id（`stream.generationId`）。 */
  liveTurnId?: string | null
  /** 流式状态（`stream.status`）。 */
  liveStatus?: string | null
}

/**
 * 按出现顺序把消息折成轮次列表。
 *
 * - `turn_id` 为空的是迁移 004 之前的老数据：不参与编号，也不显示分隔线；
 * - 轮次状态取该轮最后一条助手消息的 status（失败/取消会带出来）；
 * - 正在生成的轮如果还没落消息，补一条 `live` 条目，让顶栏能显示「第 N / N 轮」。
 */
export function buildTurnIndex(
  messages: Message[],
  options: BuildTurnIndexOptions = {},
): TurnEntry[] {
  const entries: TurnEntry[] = []
  const byId = new Map<string, TurnEntry>()

  for (const message of messages) {
    const turnId = message.turn_id
    if (!turnId) continue
    let entry = byId.get(turnId)
    if (!entry) {
      entry = {
        turnId,
        index: entries.length + 1,
        anchorMessageId: message.id,
        firstUserText: '',
        createdAt: message.created_at,
        status: 'completed',
        live: false,
      }
      byId.set(turnId, entry)
      entries.push(entry)
    }
    if (!entry.firstUserText && message.role === 'user') {
      const text = messagePlainText(message)
      if (text) entry.firstUserText = summarize(text)
    }
    if (message.role === 'assistant' && message.status) entry.status = message.status
  }

  // 终态（done/error/stopped）之后不能再把 generationId 当 live：否则顶栏和
  // 轮次轨会一直显示「生成中」。未知/缺失状态按 streaming 处理，保持原行为。
  const liveStatus = options.liveStatus ?? ''
  const ended = liveStatus === 'done' || liveStatus === 'error' || liveStatus === 'stopped'
  const liveTurnId = ended ? null : (options.liveTurnId ?? null)
  if (liveTurnId) {
    const status = LIVE_STATUS[options.liveStatus ?? ''] ?? 'streaming'
    const existing = byId.get(liveTurnId)
    if (existing) {
      existing.live = true
      existing.status = status
    } else {
      entries.push({
        turnId: liveTurnId,
        index: entries.length + 1,
        anchorMessageId: null,
        firstUserText: '',
        createdAt: '',
        status,
        live: true,
      })
    }
  }

  return entries
}

/** turnId → 条目；给分隔线取「第 N 轮」用，避免每条消息重扫一遍。 */
export function turnIndexById(turns: TurnEntry[]): Map<string, TurnEntry> {
  return new Map(turns.map((turn) => [turn.turnId, turn]))
}

/** 状态文案（与轨迹页口径一致）。 */
export function turnStatusLabel(status: string): string {
  switch (status) {
    case 'completed':
      return '完成'
    case 'failed':
      return '失败'
    case 'stopped':
    case 'cancelled':
      return '已停止'
    case 'streaming':
      return '生成中'
    case 'interrupted':
      return '已中断'
    case 'stalled':
      return '已停滞'
    default:
      return status || '完成'
  }
}

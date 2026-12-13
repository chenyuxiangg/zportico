import type { Message } from '../../api/types'

/**
 * 一轮里「产生过的文件」：来自成功的 write/edit 结果，以及 present 交付。
 *
 * 与 DSH 的 turn-deliverables 同路数：只认第一方写工具的结果元数据，
 * 不从模型正文里猜路径；同一轮同一路径只保留一条（write 后再 edit 合并）。
 */
export interface TurnFile {
  path: string
  name: string
  added: number | null
  removed: number | null
  /** write/edit 的工具结果里带的统一 diff；present 交付没有。 */
  diff: string | null
  /** 最后一次产生该文件的工具。 */
  source: 'write' | 'edit' | 'present'
  /** 该文件是否被 present 显式交付过。 */
  presented: boolean
}

interface CallInfo {
  name: string
  arguments: Record<string, unknown>
  turnId: string
}

const SUCCESS_STATUSES = new Set(['ok', 'completed'])

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function parseArguments(raw: unknown): Record<string, unknown> {
  if (isRecord(raw)) return raw
  if (typeof raw !== 'string') return {}
  try {
    const parsed = JSON.parse(raw) as unknown
    return isRecord(parsed) ? parsed : {}
  } catch {
    return {}
  }
}

export function basename(path: string): string {
  return path.split(/[\\/]/).pop() || path
}

function vendorOf(meta: Record<string, unknown>): Record<string, unknown> {
  return isRecord(meta.vendor) ? meta.vendor : {}
}

function vendorMetaOf(meta: Record<string, unknown>): Record<string, unknown> {
  const metaPart = vendorOf(meta).meta
  return isRecord(metaPart) ? metaPart : {}
}

function resultPath(call: CallInfo, meta: Record<string, unknown>): string | null {
  const vendorMeta = vendorMetaOf(meta)
  const present = isRecord(vendorMeta.present) ? vendorMeta.present : null
  if (present && typeof present.path === 'string' && present.path.trim()) {
    return present.path.trim()
  }
  if (call.name !== 'write' && call.name !== 'edit') return null
  if (typeof vendorMeta.path === 'string' && vendorMeta.path.trim()) {
    return vendorMeta.path.trim()
  }
  const argumentPath = call.arguments.path
  return typeof argumentPath === 'string' && argumentPath.trim() ? argumentPath.trim() : null
}

/**
 * 按 turn_id 汇总每轮产生的文件，保持首次出现顺序。
 *
 * 只统计成功的函数调用结果（`vendor.status` 为 ok/completed 或缺省但带 path）；
 * 失败、被拒绝、参数透传和只读工具都不算。
 */
export function collectTurnFiles(messages: Message[]): Map<string, TurnFile[]> {
  const calls = new Map<string, CallInfo>()
  for (const message of messages) {
    if (message.item_type !== 'function_call' || !message.turn_id) continue
    const meta = message.meta ?? {}
    const callId = String(meta.call_id ?? message.id)
    calls.set(callId, {
      name: String(meta.name ?? ''),
      arguments: parseArguments(meta.arguments),
      turnId: String(message.turn_id),
    })
  }

  const byTurn = new Map<string, TurnFile[]>()
  const indexed = new Map<string, TurnFile>()
  for (const message of messages) {
    if (message.item_type !== 'function_call_output') continue
    const meta = message.meta ?? {}
    const callId = String(meta.call_id ?? '')
    const call = calls.get(callId)
    if (!call) continue
    const vendor = vendorOf(meta)
    const status = typeof vendor.status === 'string' ? vendor.status : ''
    if (status && !SUCCESS_STATUSES.has(status)) continue
    const path = resultPath(call, meta)
    if (!path) continue

    const vendorMeta = vendorMetaOf(meta)
    const turnId = String(message.turn_id ?? call.turnId)
    const key = `${turnId}:${path}`
    const presented = isRecord(vendorMeta.present)
    const added = typeof vendorMeta.added === 'number' ? vendorMeta.added : null
    const removed = typeof vendorMeta.removed === 'number' ? vendorMeta.removed : null
    const diff = typeof vendorMeta.diff === 'string' ? vendorMeta.diff : null
    const source: TurnFile['source'] = presented ? 'present' : call.name === 'edit' ? 'edit' : 'write'

    const existing = indexed.get(key)
    if (existing) {
      existing.presented = existing.presented || presented
      if (presented) existing.source = 'present'
      if (added !== null) existing.added = added
      if (removed !== null) existing.removed = removed
      if (diff !== null) existing.diff = diff
      continue
    }

    const file: TurnFile = {
      path,
      name: basename(path),
      added,
      removed,
      diff,
      source,
      presented,
    }
    indexed.set(key, file)
    const list = byTurn.get(turnId) ?? []
    list.push(file)
    byTurn.set(turnId, list)
  }
  return byTurn
}

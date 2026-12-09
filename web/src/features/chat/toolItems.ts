/**
 * 历史里的工具条目配对。
 *
 * 网关把一次工具调用落成两条记录（`function_call` 与 `function_call_output`），
 * 界面上只该有一张卡片——跟流式时一样：参数、状态、结果在一张卡里。
 */

import type { Message } from '../../api/types'

/** 工具条目的 call_id（没有就退回条目 id）。 */
export function callIdOf(message: Message): string {
  return String(message.meta?.call_id ?? message.id)
}

export interface ToolPairing {
  /** call_id → 对应的结果条目（只含已经配上的）。 */
  outputs: Map<string, Message>
  /** 已经被并进调用卡片、不用再单独渲染的结果条目 id。 */
  merged: Set<string>
}

/** 把结果条目按 call_id 归到调用条目上；没有配对调用的结果保持独立。 */
export function pairToolResults(messages: Message[]): ToolPairing {
  const calls = new Set<string>()
  for (const message of messages) {
    if (message.item_type === 'function_call') calls.add(callIdOf(message))
  }

  const outputs = new Map<string, Message>()
  const merged = new Set<string>()
  for (const message of messages) {
    if (message.item_type !== 'function_call_output') continue
    const callId = callIdOf(message)
    if (!calls.has(callId)) continue
    outputs.set(callId, message)
    merged.add(message.id)
  }
  return { outputs, merged }
}

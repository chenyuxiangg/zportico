/**
 * 气泡归账：流式块什么时候该撤掉（判据 5 的前端侧）。
 *
 * 流式回答是「临时气泡」，落库后才变成正式消息。以前只按 `state.messageId`
 * 在历史里命中就撤——不判 role。问题在于注入的 user 消息（插话、goal round）
 * 也会带自己的 id 落库：用户插一句话，界面就把正在流式生成的回答整块撤掉，
 * 变成空白（DSH 对齐阶段 3 修了后端 id 归属，这里是前端对应的一半）。
 *
 * 规则：只有「id 命中且 role 是 assistant」才算回答已落库，可以撤流式块。
 * 其它 role 命中说明那是别的消息，流式块必须留着。
 */

import type { Message } from '../../api/types'

/** 流式块的去留。 */
export type StreamRetention = 'keep' | 'drop'

export interface StreamSettleInput {
  /** 服务端为这一轮流式回答分配的条目 id（可能还没有）。 */
  messageId: string | null | undefined
  /** 已经落库的消息。 */
  messages: Pick<Message, 'id' | 'role'>[]
}

/**
 * 判断流式块是否该撤掉。
 *
 * - 还没有 messageId：还不能判断，留住（界面继续显示流式内容）。
 * - id 命中且 role === 'assistant'：回答已经落库，撤掉临时块。
 * - id 命中但 role 不是 assistant：那是插话/注入消息，**不能**撤。
 * - 没命中：留住。
 */
export function streamRetention(input: StreamSettleInput): StreamRetention {
  const { messageId, messages } = input
  if (!messageId) return 'keep'
  const landed = messages.find((message) => message.id === messageId)
  if (landed && landed.role === 'assistant') return 'drop'
  return 'keep'
}

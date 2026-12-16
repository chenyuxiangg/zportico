/**
 * 消息的「没完成」判定与失败原因：纯函数部分。
 *
 * 失败的一轮正文是空的，原因只存在消息的 meta.error 里（网关的错误体同形）。
 * 没有这两条规则，界面上失败的那一轮会被整条略过——用户只看到「什么都没发生」，
 * 也不知道该换模型重试还是干别的。
 */

import type { Message } from '../../api/types'
import { referencedAttachments } from './attachments'

/** 失败原因的结构（与网关错误体同形）。 */
export interface MessageFailure {
  code: string
  message: string
  retryable: boolean
}

/** 这一条是不是「没完成的一轮」：失败、取消、停滞。 */
export function isFailedMessage(message: Message): boolean {
  const status = message.status
  return (
    status === 'error' ||
    status === 'failed' ||
    status === 'stalled' ||
    status === 'cancelled'
  )
}

/** 失败原因；没有就返回 null。 */
export function messageError(message: Message): MessageFailure | null {
  const detail = (message.meta ?? {}).error as
    | { code?: unknown; message?: unknown; retryable?: unknown }
    | undefined
  if (!detail || typeof detail !== 'object') return null
  const code = typeof detail.code === 'string' ? detail.code : ''
  const text = typeof detail.message === 'string' ? detail.message : ''
  if (!code && !text) return null
  return {
    code: code || 'message_error',
    message: text || code,
    retryable: detail.retryable === true,
  }
}

/** 这条消息在界面上有没有东西可显示（工具条目要按 item_type 单独渲染）。 */
export function isRenderable(message: Message): boolean {
  if (message.item_type && message.item_type !== 'message') return true
  // 没完成的一轮正文是空的，但一定要显示出来：否则用户看不到「这一轮失败了」。
  if (isFailedMessage(message)) return true
  return message.content.some(
    (part) =>
      part.type === 'text' ||
      part.type === 'reasoning' ||
      // 只有附件、没有正文的消息（截图直发）也得显示
      referencedAttachments([part]).length > 0,
  )
}

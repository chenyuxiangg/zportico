import { describe, expect, it } from 'vitest'

import type { Message } from '../../api/types'
import { isFailedMessage, isRenderable, messageError } from './messageFailure'

function message(partial: Partial<Message>): Message {
  return {
    id: 'msg_1',
    session_id: 'sess_1',
    parent_id: null,
    role: 'assistant',
    content: [],
    usage: null,
    status: 'completed',
    created_at: '2026-12-16T00:00:00+00:00',
    item_type: 'message',
    meta: {},
    turn_id: null,
    ...partial,
  }
}

describe('失败的一轮：判定与原因', () => {
  it('失败、取消、停滞都算「没完成」', () => {
    expect(isFailedMessage(message({ status: 'failed' }))).toBe(true)
    expect(isFailedMessage(message({ status: 'cancelled' }))).toBe(true)
    expect(isFailedMessage(message({ status: 'stalled' }))).toBe(true)
    expect(isFailedMessage(message({ status: 'error' }))).toBe(true)
    expect(isFailedMessage(message({ status: 'completed' }))).toBe(false)
  })

  it('失败原因从 meta.error 里取', () => {
    const failure = messageError(
      message({
        status: 'failed',
        meta: {
          error: {
            code: 'upstream_error',
            message: 'MoonshotException - the message at position 2 must not be empty',
            retryable: false,
          },
        },
      }),
    )
    expect(failure).toEqual({
      code: 'upstream_error',
      message: 'MoonshotException - the message at position 2 must not be empty',
      retryable: false,
    })
  })

  it('没有原因就返回 null（界面退回通用文案）', () => {
    expect(messageError(message({ status: 'failed' }))).toBeNull()
    expect(messageError(message({ status: 'failed', meta: { error: {} } }))).toBeNull()
  })

  it('失败的那一轮即使正文为空也要显示出来', () => {
    // 这是「用户不知道自己这一轮失败了」的判据：正文空 ≠ 不显示。
    expect(isRenderable(message({ status: 'failed' }))).toBe(true)
    expect(isRenderable(message({ status: 'cancelled' }))).toBe(true)
  })

  it('普通空消息照样不显示', () => {
    expect(isRenderable(message({ status: 'completed' }))).toBe(false)
  })

  it('工具条目照旧显示', () => {
    expect(
      isRenderable(
        message({
          status: 'completed',
          item_type: 'function_call',
          meta: { call_id: 'call_1', name: 'bash', arguments: { command: 'ls' } },
        }),
      ),
    ).toBe(true)
  })
})

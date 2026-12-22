import { describe, expect, it } from 'vitest'

import type { Message } from '../../api/types'
import { isFailedMessage, isRenderable, isSuspiciousEnd, messageError } from './messageFailure'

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


describe('可疑收尾：只回计划、没有工具调用', () => {
  it('meta 带 suspicious_end 的正文要给出提示', () => {
    expect(
      isSuspiciousEnd(
        message({
          status: 'completed',
          content: [{ type: 'text', text: '0.1.108 未被占用。版本一致性用例先跑一遍，再提交：' }],
          meta: { suspicious_end: true, dangling_nudges: 2 },
        }),
      ),
    ).toBe(true)
  })

  it('普通完成、失败轮、没有标记都不算可疑收尾', () => {
    expect(isSuspiciousEnd(message({ status: 'completed' }))).toBe(false)
    expect(
      isSuspiciousEnd(
        message({ status: 'completed', content: [{ type: 'text', text: '做完了。' }] }),
      ),
    ).toBe(false)
    expect(
      isSuspiciousEnd(message({ status: 'failed', meta: { suspicious_end: true } })),
    ).toBe(false)
  })

  it('可疑收尾不影响「可渲染」判定', () => {
    // 正文本来就有文本，提示只是附加的一条说明。
    expect(
      isRenderable(
        message({
          status: 'completed',
          content: [{ type: 'text', text: '再提交：' }],
          meta: { suspicious_end: true },
        }),
      ),
    ).toBe(true)
  })
})

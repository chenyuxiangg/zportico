import { describe, expect, it } from 'vitest'

import type { SSEFrame } from '../../api/sse'
import { decideSyncFrame } from './syncFold'

function frame(event: string, data: Record<string, unknown>, id = '1'): SSEFrame {
  return { event, data: JSON.stringify(data), id }
}

describe('decideSyncFrame', () => {
  it('ready 帧什么都不做', () => {
    expect(decideSyncFrame(frame('stream.ready', { session_id: 's1' }))).toEqual({
      fold: false,
      refresh: false,
      finished: false,
    })
  })

  it('别的设备的正文要折叠，自己那一轮跳过', () => {
    const other = frame('text.delta', { request_id: 'req_b', text: '你好' })
    expect(decideSyncFrame(other, { localRequestId: 'req_a' }).fold).toBe(true)
    expect(decideSyncFrame(other, { localRequestId: 'req_b' }).fold).toBe(false)
  })

  it('状态事件只刷新不折叠，结束事件同时收尾', () => {
    expect(decideSyncFrame(frame('message.appended', { message_seq: 3 }))).toEqual({
      fold: false,
      refresh: true,
      finished: false,
    })
    expect(decideSyncFrame(frame('done', { request_id: 'req_a' }, '9'))).toEqual({
      fold: false,
      refresh: true,
      finished: true,
    })
  })

  it('自己的轮次结束也要刷新（消息已经落库）', () => {
    const decision = decideSyncFrame(frame('done', { request_id: 'req_a' }), {
      localRequestId: 'req_a',
    })
    expect(decision.refresh).toBe(true)
    expect(decision.fold).toBe(false)
  })

  it('坏掉的 JSON 不炸', () => {
    expect(decideSyncFrame({ event: 'text.delta', data: '{bad' })).toEqual({
      fold: false,
      refresh: false,
      finished: false,
    })
  })
})

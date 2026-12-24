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

  it('工具循环中间那轮的 end 不算结束（脱机重放不能被清屏）', () => {
    expect(
      decideSyncFrame(frame('end', { request_id: 'req_a', finish_reason: 'tool_calls' })),
    ).toEqual({ fold: false, refresh: false, finished: false })
  })

  it('收尾那轮的 end 才算结束', () => {
    for (const reason of ['stop', 'error', 'budget', 'dangling', 'length']) {
      expect(decideSyncFrame(frame('end', { request_id: 'req_a', finish_reason: reason }))).toEqual({
        fold: false,
        refresh: true,
        finished: true,
      })
    }
  })

  it('没有 finish_reason 的 end 不当结束（宁可少收一次尾，也不再清屏）', () => {
    expect(decideSyncFrame(frame('end', { request_id: 'req_a' })).finished).toBe(false)
  })

  it('自己那一轮的中间轮次 end 也不刷新（不然几百轮会把查询刷爆）', () => {
    const decision = decideSyncFrame(
      frame('end', { request_id: 'req_a', finish_reason: 'tool_calls' }),
      { localRequestId: 'req_a' },
    )
    expect(decision).toEqual({ fold: false, refresh: false, finished: false })
  })

  it('一轮长任务整轮重放：中间几百个 end 都不收尾，直到最后那个 stop', () => {
    const decisions = []
    for (let round = 1; round <= 300; round += 1) {
      decisions.push(decideSyncFrame(frame('start', { request_id: 'req_a' })))
      decisions.push(decideSyncFrame(frame('assistant.stream', { request_id: 'req_a' })))
      decisions.push(
        decideSyncFrame(frame('end', { request_id: 'req_a', finish_reason: 'tool_calls' })),
      )
    }
    // 重放过程中一次都不能收尾、也不能触发刷新：收尾会让调用方 reset() 清空已重放内容
    expect(decisions.some((decision) => decision.finished)).toBe(false)
    expect(decisions.some((decision) => decision.refresh)).toBe(false)
    const last = decideSyncFrame(frame('end', { request_id: 'req_a', finish_reason: 'stop' }))
    expect(last.finished).toBe(true)
  })
})

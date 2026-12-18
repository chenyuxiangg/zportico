import { describe, expect, it } from 'vitest'

import { streamRetention } from './bubbleLedger'

describe('streamRetention（气泡归账）', () => {
  it('还没有 messageId 时留住流式块', () => {
    expect(streamRetention({ messageId: null, messages: [] })).toBe('keep')
    expect(streamRetention({ messageId: undefined, messages: [] })).toBe('keep')
  })

  it('assistant 回答落库后撤掉流式块', () => {
    expect(
      streamRetention({
        messageId: 'm1',
        messages: [{ id: 'm1', role: 'assistant' }],
      }),
    ).toBe('drop')
  })

  it('插话（role=user）命中同一个 id 也不许撤（判据 5）', () => {
    expect(
      streamRetention({
        messageId: 'm1',
        messages: [{ id: 'm1', role: 'user' }],
      }),
    ).toBe('keep')
  })

  it('tool 条目命中也不撤', () => {
    expect(
      streamRetention({
        messageId: 'm1',
        messages: [{ id: 'm1', role: 'tool' }],
      }),
    ).toBe('keep')
  })

  it('id 没命中时留住', () => {
    expect(
      streamRetention({
        messageId: 'm9',
        messages: [{ id: 'm1', role: 'assistant' }],
      }),
    ).toBe('keep')
  })

  it('列表里有多条时按 id 精确定位', () => {
    const messages = [
      { id: 'u1', role: 'user' as const },
      { id: 'a1', role: 'assistant' as const },
    ]
    expect(streamRetention({ messageId: 'u1', messages })).toBe('keep')
    expect(streamRetention({ messageId: 'a1', messages })).toBe('drop')
  })
})

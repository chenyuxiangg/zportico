import { describe, expect, it } from 'vitest'

import type { Message } from '../../api/types'
import { mergeEarlierMessages } from './messagePaging'

function message(id: string, turn: string): Message {
  return {
    id,
    session_id: 's1',
    parent_id: null,
    role: 'user',
    content: [{ type: 'text', text: id }],
    usage: null,
    status: 'completed',
    created_at: '2026-12-14T00:00:00Z',
    item_type: 'message',
    meta: {},
    turn_id: turn,
  }
}

describe('mergeEarlierMessages', () => {
  it('没有更早页时原样返回最新页', () => {
    const latest = [message('c', 't2')]
    expect(mergeEarlierMessages([], latest)).toBe(latest)
  })

  it('更早页拼在前面，保持从旧到新', () => {
    const merged = mergeEarlierMessages([message('a', 't1'), message('b', 't1')], [message('c', 't2')])
    expect(merged.map((item) => item.id)).toEqual(['a', 'b', 'c'])
  })

  it('重叠的消息只保留一份（不重复渲染同一轮）', () => {
    const merged = mergeEarlierMessages([message('a', 't1'), message('b', 't1')], [message('b', 't1'), message('c', 't2')])
    expect(merged.map((item) => item.id)).toEqual(['a', 'b', 'c'])
  })
})

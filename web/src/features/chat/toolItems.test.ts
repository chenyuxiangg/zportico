import { describe, expect, it } from 'vitest'

import type { Message } from '../../api/types'
import { callIdOf, pairToolResults } from './toolItems'

function item(overrides: Partial<Message> & Pick<Message, 'id' | 'item_type'>): Message {
  return {
    session_id: 'sess_1',
    parent_id: null,
    role: 'assistant',
    content: [],
    usage: null,
    status: 'completed',
    created_at: '2026-12-09T00:00:00Z',
    meta: {},
    ...overrides,
  }
}

const call = item({
  id: 'm_call',
  item_type: 'function_call',
  meta: { call_id: 'call_1', name: 'read_text_file', arguments: { path: 'h3-note.md' } },
})

const output = item({
  id: 'm_out',
  item_type: 'function_call_output',
  role: 'tool',
  content: [{ type: 'text', text: '笔记内容' }],
  meta: { call_id: 'call_1', name: 'read_text_file', vendor: { status: 'ok' } },
})

describe('pairToolResults', () => {
  it('把结果并到调用上，结果条目不再单独渲染', () => {
    const { outputs, merged } = pairToolResults([call, output])
    expect(outputs.get('call_1')?.id).toBe('m_out')
    expect(merged.has('m_out')).toBe(true)
  })

  it('还没结果的调用不配对（等审批的卡片据此显示按钮）', () => {
    const { outputs, merged } = pairToolResults([call])
    expect(outputs.size).toBe(0)
    expect(merged.size).toBe(0)
  })

  it('没有配对调用的结果条目保持独立', () => {
    const orphan = { ...output, id: 'm_orphan', meta: { call_id: 'call_9' } }
    const { outputs, merged } = pairToolResults([orphan])
    expect(outputs.size).toBe(0)
    expect(merged.has('m_orphan')).toBe(false)
  })

  it('普通消息不参与配对', () => {
    const plain = item({
      id: 'm_text',
      item_type: 'message',
      content: [{ type: 'text', text: '你好' }],
    })
    const { outputs, merged } = pairToolResults([plain, call, output])
    expect(outputs.size).toBe(1)
    expect(merged.size).toBe(1)
  })
})

describe('callIdOf', () => {
  it('优先用 meta 里的 call_id', () => {
    expect(callIdOf(call)).toBe('call_1')
  })

  it('没有 call_id 时退回条目 id', () => {
    expect(callIdOf(item({ id: 'm_x', item_type: 'function_call' }))).toBe('m_x')
  })
})

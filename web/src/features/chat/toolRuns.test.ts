import { describe, expect, it } from 'vitest'

import type { Message } from '../../api/types'
import { collectToolRuns, isFailedRun, totalDurationMs } from './toolRuns'

function message(patch: Partial<Message>): Message {
  return {
    id: 'm1',
    session_id: 's1',
    parent_id: null,
    role: 'assistant',
    content: [],
    usage: null,
    status: 'completed',
    created_at: '2026-01-01T00:00:00Z',
    ...patch,
  }
}

describe('collectToolRuns', () => {
  it('把一轮里的调用与结果配成一条工具记录', () => {
    const messages: Message[] = [
      message({
        id: 'call1',
        item_type: 'function_call',
        turn_id: 't1',
        meta: { call_id: 'c1', name: 'bash', arguments: { command: 'pytest' } },
      }),
      message({
        id: 'out1',
        role: 'tool',
        item_type: 'function_call_output',
        turn_id: 't1',
        content: [{ type: 'text', text: 'ok' }],
        meta: {
          call_id: 'c1',
          name: 'bash',
          vendor: { status: 'ok', meta: { exit_code: 0, duration_ms: 1200 } },
        },
      }),
    ]
    const runs = collectToolRuns(messages).get('t1') ?? []
    expect(runs).toHaveLength(1)
    expect(runs[0]).toMatchObject({
      callId: 'c1',
      name: 'bash',
      status: 'ok',
      output: 'ok',
    })
    expect(totalDurationMs(runs)).toBe(1200)
    expect(isFailedRun(runs[0])).toBe(false)
  })

  it('没有结果时状态是 pending，失败结果计入失败', () => {
    const messages: Message[] = [
      message({
        id: 'call1',
        item_type: 'function_call',
        turn_id: 't1',
        meta: { call_id: 'c1', name: 'write', arguments: {} },
      }),
      message({
        id: 'call2',
        item_type: 'function_call',
        turn_id: 't1',
        meta: { call_id: 'c2', name: 'edit', arguments: {} },
      }),
      message({
        id: 'out2',
        role: 'tool',
        item_type: 'function_call_output',
        turn_id: 't1',
        content: [],
        meta: {
          call_id: 'c2',
          vendor: { status: 'error', error: { name: 'EditError', code: 'TOOL_FAILED' } },
        },
      }),
    ]
    const runs = collectToolRuns(messages).get('t1') ?? []
    expect(runs).toHaveLength(2)
    expect(runs[0].status).toBe('pending')
    expect(isFailedRun(runs[0])).toBe(false)
    expect(isFailedRun(runs[1])).toBe(true)
  })
})

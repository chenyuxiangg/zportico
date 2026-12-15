import { describe, expect, it } from 'vitest'

import type { SessionEvent } from '../../api/types'
import { buildTurns } from './TrajectoryView'

const SESSION = 'sess_live'
const TURN = `${SESSION}:req_live`

function event(
  index: number,
  type: string,
  payload: Record<string, unknown> = {},
): SessionEvent {
  return {
    id: `e${index}`,
    session_id: SESSION,
    turn_id: TURN,
    seq: 1_000_000 + index,
    stream_seq: 100 + index,
    type,
    payload: { request_id: 'req_live', ...payload },
    created_at: '2026-01-01T00:00:00Z',
  }
}

describe('buildTurns 实时步骤', () => {
  it('step.start 先出现为生成中，step.end 原地更新', () => {
    const base = [
      event(0, 'turn.start'),
      event(1, 'step.start', { round: 1 }),
    ]
    let turns = buildTurns(base)
    expect(turns).toHaveLength(1)
    expect(turns[0].status).toBe('running')
    expect(turns[0].rows).toHaveLength(1)
    expect(turns[0].rows[0]).toMatchObject({
      kind: 'step',
      round: 1,
      running: true,
      durationMs: null,
    })

    turns = buildTurns([
      ...base,
      event(2, 'step.end', {
        round: 1,
        duration_ms: 1200,
        ttft_ms: 300,
        usage: { input_tokens: 10, output_tokens: 2 },
        tool_calls: 1,
        finish_reason: 'stop',
      }),
    ])
    expect(turns[0].rows).toHaveLength(1)
    expect(turns[0].rows[0]).toMatchObject({
      kind: 'step',
      round: 1,
      running: false,
      durationMs: 1200,
      input: 10,
      output: 2,
    })
  })

  it('turn.end 收尾状态', () => {
    const turns = buildTurns([
      event(0, 'turn.start'),
      event(1, 'turn.end', { status: 'completed', duration_ms: 5000 }),
    ])
    expect(turns[0].status).toBe('completed')
    expect(turns[0].durationMs).toBe(5000)
  })
})

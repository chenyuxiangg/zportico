import { describe, expect, it, vi } from 'vitest'

import { fetchTrajectoryEvents } from './trajectoryEvents'
import type { SessionEvent } from '../../api/types'

function event(index: number): SessionEvent {
  return {
    id: `e${index}`,
    session_id: 'sess',
    turn_id: `turn-${Math.floor(index / 100)}`,
    seq: index,
    stream_seq: index,
    type: 'step.end',
    payload: {},
    created_at: '2026-01-01T00:00:00Z',
  }
}

describe('fetchTrajectoryEvents', () => {
  it('翻完所有页（1107 条 / 6 页）', async () => {
    const pages = [200, 200, 200, 200, 200, 107]
    let offset = 0
    const listPage = vi.fn(async (_sid: string, opts: { cursor?: string }) => {
      const index = opts.cursor ? Number(opts.cursor) : 0
      const count = pages[index]
      const items = Array.from({ length: count }, (_, i) => event(offset + i))
      offset += count
      return { items, next_cursor: index + 1 < pages.length ? String(index + 1) : null }
    })

    const items = await fetchTrajectoryEvents('sess', listPage)
    expect(items).toHaveLength(1107)
    expect(listPage).toHaveBeenCalledTimes(6)
  })

  it('没有 next_cursor 时停止', async () => {
    const listPage = vi.fn(async () => ({ items: [event(0)], next_cursor: null }))
    const items = await fetchTrajectoryEvents('sess', listPage)
    expect(items).toHaveLength(1)
    expect(listPage).toHaveBeenCalledTimes(1)
  })

  it('有上限，避免无限循环', async () => {
    const listPage = vi.fn(async (_sid: string, opts: { cursor?: string }) => ({
      items: [event(Number(opts.cursor ?? 0))],
      next_cursor: String(Number(opts.cursor ?? 0) + 1),
    }))
    const items = await fetchTrajectoryEvents('sess', listPage, 3)
    expect(items).toHaveLength(3)
    expect(listPage).toHaveBeenCalledTimes(3)
  })
})

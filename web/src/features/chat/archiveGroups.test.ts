import { describe, expect, it } from 'vitest'

import type { Session, SessionFolder } from '../../api/types'
import { archiveSummary, groupArchives } from './archiveGroups'

function session(id: string, folderId: string | null, updatedAt: string): Session {
  return {
    id,
    title: id,
    model: 'fake',
    created_at: updatedAt,
    updated_at: updatedAt,
    message_count: 1,
    project_id: null,
    folder_id: folderId,
    archived_at: folderId ? updatedAt : null,
  }
}

function folder(id: string, key: string, periodStart: string, scope = ''): SessionFolder {
  return {
    id,
    scope,
    key,
    label: `2026 年第 ${Number(key.slice(-2))} 周`,
    kind: 'archive',
    period_start: periodStart,
    created_at: `${periodStart}T15:00:00+00:00`,
    session_count: 0,
  }
}

describe('groupArchives', () => {
  it('按目录归组，新的一周在前', () => {
    const groups = groupArchives(
      [folder('f10', '2026-W10', '2026-03-02'), folder('f11', '2026-W11', '2026-03-09')],
      [
        session('a', 'f10', '2026-03-02T02:00:00+00:00'),
        session('b', 'f11', '2026-03-09T02:00:00+00:00'),
      ],
    )
    expect(groups.map((group) => group.folder.id)).toEqual(['f11', 'f10'])
  })

  it('组内按最后对话时间倒序', () => {
    const groups = groupArchives(
      [folder('f10', '2026-W10', '2026-03-02')],
      [
        session('old', 'f10', '2026-03-02T02:00:00+00:00'),
        session('new', 'f10', '2026-03-05T02:00:00+00:00'),
      ],
    )
    expect(groups[0].sessions.map((item) => item.id)).toEqual(['new', 'old'])
  })

  it('空目录不显示：会话被移出归档后留不下空壳', () => {
    const groups = groupArchives([folder('f10', '2026-W10', '2026-03-02')], [])
    expect(groups).toEqual([])
  })

  it('活跃会话（没有 folder_id）不混进归档', () => {
    const groups = groupArchives(
      [folder('f10', '2026-W10', '2026-03-02')],
      [session('active', null, '2026-03-02T02:00:00+00:00')],
    )
    expect(groups).toEqual([])
  })

  it('找不到目录的会话被丢掉，而不是凭空造一个目录', () => {
    const groups = groupArchives(
      [folder('f10', '2026-W10', '2026-03-02')],
      [
        session('a', 'f10', '2026-03-02T02:00:00+00:00'),
        session('orphan', 'f-unknown', '2026-03-03T02:00:00+00:00'),
      ],
    )
    expect(groups).toHaveLength(1)
    expect(groups[0].sessions.map((item) => item.id)).toEqual(['a'])
  })

  it('摘要给出会话数与周目录数', () => {
    const groups = groupArchives(
      [folder('f10', '2026-W10', '2026-03-02'), folder('f11', '2026-W11', '2026-03-09')],
      [
        session('a', 'f10', '2026-03-02T02:00:00+00:00'),
        session('b', 'f11', '2026-03-09T02:00:00+00:00'),
        session('c', 'f11', '2026-03-10T02:00:00+00:00'),
      ],
    )
    expect(archiveSummary(groups)).toBe('3 个会话 · 2 个周目录')
  })
})

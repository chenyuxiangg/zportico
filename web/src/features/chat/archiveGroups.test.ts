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

function week(id: string, key: string, periodStart: string): SessionFolder {
  return {
    id,
    parent_id: null,
    scope: '',
    key,
    label: `${key.slice(0, 4)} 年第 ${Number(key.slice(-2))} 周`,
    kind: 'archive',
    period_start: periodStart,
    created_at: `${periodStart}T15:00:00+00:00`,
    session_count: 0,
  }
}

function project(
  id: string,
  parentId: string,
  key: string,
  label: string,
  scope = `proj-${id}`,
): SessionFolder {
  return {
    id,
    parent_id: parentId,
    scope,
    key,
    label,
    kind: 'archive',
    period_start: null,
    created_at: '2026-03-02T15:00:00+00:00',
    session_count: 0,
  }
}

describe('groupArchives', () => {
  it('拼成 周 → 项目 → 会话 三级', () => {
    const groups = groupArchives(
      [
        week('w10', '2026-W10', '2026-03-02'),
        project('p10a', 'w10', '2026-W10', 'ZPortico'),
        project('p10b', 'w10', '2026-W10', '普通对话', ''),
        week('w09', '2026-W09', '2026-02-23'),
        project('p09a', 'w09', '2026-W09', 'ZPortico'),
      ],
      [
        session('a', 'p10a', '2026-03-03T02:00:00+00:00'),
        session('b', 'p10b', '2026-03-04T02:00:00+00:00'),
        session('c', 'p09a', '2026-02-24T02:00:00+00:00'),
      ],
    )
    // 新的周在前
    expect(groups.map((group) => group.folder.key)).toEqual(['2026-W10', '2026-W09'])
    // 项目按名字排，「普通对话」垫底
    expect(groups[0].projects.map((item) => item.folder.label)).toEqual(['ZPortico', '普通对话'])
    expect(groups[0].sessionCount).toBe(2)
    expect(groups[0].projects[0].sessions.map((item) => item.id)).toEqual(['a'])
    expect(groups[1].sessionCount).toBe(1)
  })

  it('项目内的会话按最后对话时间倒序', () => {
    const groups = groupArchives(
      [week('w10', '2026-W10', '2026-03-02'), project('p', 'w10', '2026-W10', 'A')],
      [
        session('old', 'p', '2026-03-02T02:00:00+00:00'),
        session('new', 'p', '2026-03-05T02:00:00+00:00'),
      ],
    )
    expect(groups[0].projects[0].sessions.map((item) => item.id)).toEqual(['new', 'old'])
  })

  it('没有会话的项目/周不显示', () => {
    const groups = groupArchives(
      [
        week('w10', '2026-W10', '2026-03-02'),
        project('empty', 'w10', '2026-W10', '空项目'),
        week('w09', '2026-W09', '2026-02-23'),
      ],
      [session('a', 'gone', '2026-03-03T02:00:00+00:00')],
    )
    expect(groups).toEqual([])
  })

  it('挂在周目录上的会话不显示（只有项目层才是叶子）', () => {
    const groups = groupArchives([week('w10', '2026-W10', '2026-03-02')], [
      session('a', 'w10', '2026-03-03T02:00:00+00:00'),
    ])
    expect(groups).toEqual([])
  })

  it('目录顺序打乱也能按周倒序', () => {
    const groups = groupArchives(
      [
        week('w09', '2026-W09', '2026-02-23'),
        week('w10', '2026-W10', '2026-03-02'),
        project('p9', 'w09', '2026-W09', 'A'),
        project('p10', 'w10', '2026-W10', 'A'),
      ],
      [
        session('a', 'p9', '2026-02-24T02:00:00+00:00'),
        session('b', 'p10', '2026-03-03T02:00:00+00:00'),
      ],
    )
    expect(groups.map((group) => group.folder.key)).toEqual(['2026-W10', '2026-W09'])
  })

  it('archiveSummary 数会话、周、项目', () => {
    const groups = groupArchives(
      [
        week('w10', '2026-W10', '2026-03-02'),
        project('p1', 'w10', '2026-W10', 'A'),
        project('p2', 'w10', '2026-W10', 'B'),
        week('w09', '2026-W09', '2026-02-23'),
        project('p3', 'w09', '2026-W09', 'A'),
      ],
      [
        session('a', 'p1', '2026-03-02T02:00:00+00:00'),
        session('b', 'p2', '2026-03-09T02:00:00+00:00'),
        session('c', 'p3', '2026-03-10T02:00:00+00:00'),
      ],
    )
    expect(archiveSummary(groups)).toBe('3 个会话 · 2 周 · 3 个项目')
  })
})

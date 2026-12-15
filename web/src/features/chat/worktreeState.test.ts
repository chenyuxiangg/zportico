import { describe, expect, it } from 'vitest'

import type { Session, WorktreeStatusResponse } from '../../api/types'
import { hasWorktree, isWorktreeMerged, worktreeTarget } from './worktreeState'

function session(overrides: Partial<Session> = {}): Session {
  return {
    id: 's1',
    title: 't',
    model: 'm',
    created_at: '2026-12-15T00:00:00Z',
    updated_at: '2026-12-15T00:00:00Z',
    message_count: 0,
    ...overrides,
  }
}

function status(overrides: Partial<WorktreeStatusResponse> = {}): WorktreeStatusResponse {
  return {
    session_id: 's1',
    branch: 'ade/s1',
    base_ref: 'main',
    worktree: '/repo/.ade/worktrees/s1',
    status: 'active',
    dirty: false,
    commits_ahead: 0,
    target: 'main',
    files: [],
    ...overrides,
  }
}

describe('hasWorktree', () => {
  it('active 与 merged 都算挂着 worktree', () => {
    expect(hasWorktree(session({ branch: 'ade/s1', worktree_status: 'active' }))).toBe(true)
    expect(hasWorktree(session({ branch: 'ade/s1', worktree_status: 'merged' }))).toBe(true)
  })

  it('degraded / none / 没分支都不算', () => {
    expect(hasWorktree(session({ branch: 'ade/s1', worktree_status: 'degraded' }))).toBe(false)
    expect(hasWorktree(session({ worktree_status: 'none' }))).toBe(false)
    expect(hasWorktree(session({ branch: null, worktree_status: 'active' }))).toBe(false)
    expect(hasWorktree(undefined)).toBe(false)
  })
})

describe('isWorktreeMerged', () => {
  it('有 git 现状时以现状为准：缓存说 merged，但分支又领先就不算已合并', () => {
    const cached = session({ branch: 'ade/s1', worktree_status: 'merged' })
    expect(isWorktreeMerged(cached, status({ status: 'active' }))).toBe(false)
    expect(isWorktreeMerged(cached, status({ status: 'merged' }))).toBe(true)
  })

  it('还没有 git 现状时退回会话缓存', () => {
    expect(isWorktreeMerged(session({ worktree_status: 'merged' }))).toBe(true)
    expect(isWorktreeMerged(session({ worktree_status: 'active' }))).toBe(false)
    expect(isWorktreeMerged(undefined)).toBe(false)
  })
})

describe('worktreeTarget', () => {
  it('用后端返回的合并目标，缺省 main', () => {
    expect(worktreeTarget(status({ target: 'trunk' }))).toBe('trunk')
    expect(worktreeTarget(status({ target: '' }))).toBe('main')
    expect(worktreeTarget(undefined)).toBe('main')
  })
})

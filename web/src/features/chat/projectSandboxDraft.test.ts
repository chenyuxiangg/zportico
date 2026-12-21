import { describe, expect, it } from 'vitest'

import type { ProjectSandboxPolicy } from '../../api/types'
import { draftFrom, lines, toPayload } from './projectSandboxDraft'

function policy(overrides: ProjectSandboxPolicy['overrides'] = {}): ProjectSandboxPolicy {
  return {
    project_id: 'p1',
    overrides,
    inherited: {
      bash_sandbox: 'auto',
      sandbox_network: true,
      approval_mode: 'manual',
      auto_approve: [],
      secret_masks: [],
      extra_read_roots: [],
      extra_write_roots: [],
    },
    effective: {
      bash_sandbox: 'auto',
      sandbox_network: true,
      approval_mode: 'manual',
      auto_approve: [],
      secret_masks: [],
      extra_read_roots: [],
      extra_write_roots: [],
    },
    allow_relax: false,
    fields: [],
  }
}

describe('lines', () => {
  it('按行切分、去掉空白与空行', () => {
    expect(lines('  /a \n\n /b\n  ')).toEqual(['/a', '/b'])
  })

  it('空串得到空数组', () => {
    expect(lines('   \n  ')).toEqual([])
  })
})

describe('draftFrom', () => {
  it('没设的字段是「继承」而不是空值', () => {
    const draft = draftFrom(policy())
    expect(draft.sandbox).toBe('')
    expect(draft.network).toBe(null)
    expect(draft.approval).toBe('')
  })

  it('已设置的额外目录按行还原到输入框', () => {
    const draft = draftFrom(
      policy({ extra_read_roots: ['/srv/docs'], extra_write_roots: ['/srv/cache'] }),
    )
    expect(draft.extraReadRoots).toBe('/srv/docs')
    expect(draft.extraWriteRoots).toBe('/srv/cache')
  })
})

describe('toPayload', () => {
  it('空草稿得到空覆盖（全部继承）', () => {
    expect(toPayload(draftFrom(policy()))).toEqual({})
  })

  it('空白的额外目录不会被当成「授权了空列表」提交', () => {
    const draft = draftFrom(policy())
    draft.extraReadRoots = '   \n '
    draft.extraWriteRoots = ''
    const payload = toPayload(draft)
    expect(payload.extra_read_roots).toBeUndefined()
    expect(payload.extra_write_roots).toBeUndefined()
  })

  it('填了额外目录就按行提交（去掉空行与首尾空白）', () => {
    const draft = draftFrom(policy())
    draft.extraReadRoots = ' /srv/docs \n\n /srv/specs '
    draft.extraWriteRoots = '/srv/cache'
    expect(toPayload(draft)).toEqual({
      extra_read_roots: ['/srv/docs', '/srv/specs'],
      extra_write_roots: ['/srv/cache'],
    })
  })

  it('额外目录与其它覆盖可以同时提交', () => {
    const draft = draftFrom(policy())
    draft.sandbox = 'bwrap'
    draft.network = false
    draft.extraReadRoots = '/srv/docs'
    expect(toPayload(draft)).toEqual({
      bash_sandbox: 'bwrap',
      sandbox_network: false,
      extra_read_roots: ['/srv/docs'],
    })
  })
})

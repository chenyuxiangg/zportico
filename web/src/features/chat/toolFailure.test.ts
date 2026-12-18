import { describe, expect, it } from 'vitest'

import { readToolFailure, toolFailureLabel } from './toolFailure'

describe('toolFailureLabel', () => {
  it('DSH 对齐的码有中文说明', () => {
    expect(toolFailureLabel('APPROVAL_REJECTED')).toBe('审批被拒绝')
    expect(toolFailureLabel('TOOL_TIMEOUT')).toBe('执行超时')
    expect(toolFailureLabel('UNKNOWN_TOOL')).toBe('工具未注册')
    expect(toolFailureLabel('ABORTED_BEFORE_DISPATCH')).toBe('未派发即中止')
  })

  it('没登记的码原样返回，不猜', () => {
    expect(toolFailureLabel('WEIRD_CODE')).toBe('WEIRD_CODE')
    expect(toolFailureLabel('')).toBeNull()
    expect(toolFailureLabel(undefined)).toBeNull()
  })
})

describe('readToolFailure', () => {
  it('从 vendor 里读出结构化错误', () => {
    const failure = readToolFailure({
      status: 'error',
      error: { name: 'bash', code: 'TOOL_FAILED', reason: '炸了' },
    })
    expect(failure).toEqual({ name: 'bash', code: 'TOOL_FAILED', reason: '炸了' })
  })

  it('没有 error 或没有 code 时返回 null', () => {
    expect(readToolFailure(undefined)).toBeNull()
    expect(readToolFailure({ status: 'ok' })).toBeNull()
    expect(readToolFailure({ error: { name: 'bash' } })).toBeNull()
    expect(readToolFailure({ error: 'unregistered' })).toBeNull()
  })
})

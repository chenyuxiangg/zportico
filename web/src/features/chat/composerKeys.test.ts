import { describe, expect, it } from 'vitest'

import { isSendKey } from './composerKeys'

describe('isSendKey', () => {
  it('Enter 发送', () => {
    expect(isSendKey({ key: 'Enter' })).toBe(true)
  })

  it('Ctrl/Cmd+Enter 不发送（用于换行）', () => {
    expect(isSendKey({ key: 'Enter', ctrlKey: true })).toBe(false)
    expect(isSendKey({ key: 'Enter', metaKey: true })).toBe(false)
  })

  it('输入法组字中的 Enter 不发送', () => {
    expect(isSendKey({ key: 'Enter', isComposing: true })).toBe(false)
  })

  it('其他键不发送', () => {
    expect(isSendKey({ key: 'a' })).toBe(false)
    expect(isSendKey({ key: 'Escape' })).toBe(false)
  })
})

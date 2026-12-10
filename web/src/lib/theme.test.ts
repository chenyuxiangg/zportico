import { describe, expect, it } from 'vitest'

import {
  THEME_STORAGE_KEY,
  loadThemeMode,
  resolveTheme,
} from './theme'

describe('resolveTheme', () => {
  it('system 跟随系统', () => {
    expect(resolveTheme('system', true)).toBe('dark')
    expect(resolveTheme('system', false)).toBe('light')
  })

  it('固定模式不受系统影响', () => {
    expect(resolveTheme('light', true)).toBe('light')
    expect(resolveTheme('dark', false)).toBe('dark')
  })
})

describe('loadThemeMode', () => {
  it('读出已保存的模式', () => {
    const storage = { getItem: (key: string) => (key === THEME_STORAGE_KEY ? 'dark' : null) }
    expect(loadThemeMode(storage)).toBe('dark')
  })

  it('非法值回退 system', () => {
    expect(loadThemeMode({ getItem: () => 'purple' })).toBe('system')
    expect(loadThemeMode({ getItem: () => null })).toBe('system')
  })

  it('storage 不可用时回退 system', () => {
    expect(
      loadThemeMode({
        getItem: () => {
          throw new Error('denied')
        },
      }),
    ).toBe('system')
    expect(loadThemeMode(null)).toBe('system')
  })
})

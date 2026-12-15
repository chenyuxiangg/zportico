import { describe, expect, it } from 'vitest'

import { APP_VERSION } from './version'

/**
 * 版本号来自 `src/portico/version.py`（vite.config.ts 注入 `__APP_VERSION__`），
 * 前端不应再有第二份字面量。
 */
describe('APP_VERSION', () => {
  it('是 x.y.z 形式', () => {
    expect(APP_VERSION).toMatch(/^\d+\.\d+\.\d+$/)
  })

  it('不是占位值', () => {
    expect(APP_VERSION).not.toBe('unknown')
  })

  it('与后端版本文件一致', async () => {
    const { readFileSync } = await import('node:fs')
    const path = new URL('../../../src/portico/version.py', import.meta.url)
    const source = readFileSync(path, 'utf8')
    const match = source.match(/^__version__\s*=\s*["']([^"']+)["']/m)
    expect(match?.[1]).toBe(APP_VERSION)
  })
})

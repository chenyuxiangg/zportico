import { describe, expect, it } from 'vitest'

import { isHtmlPath, shortPath } from './fileKinds'

describe('isHtmlPath', () => {
  it('识别 .html / .htm（大小写不敏感）', () => {
    expect(isHtmlPath('preview.html')).toBe(true)
    expect(isHtmlPath('docs/report.HTM')).toBe(true)
    expect(isHtmlPath('a.HTML')).toBe(true)
  })

  it('其他扩展名与空值不误判', () => {
    expect(isHtmlPath('preview.html.txt')).toBe(false)
    expect(isHtmlPath('main.py')).toBe(false)
    expect(isHtmlPath(null)).toBe(false)
    expect(isHtmlPath(undefined)).toBe(false)
  })
})

describe('shortPath', () => {
  it('超长路径保留尾部', () => {
    const path = `very/long/${'a'.repeat(60)}/file.html`
    const short = shortPath(path, 20)
    expect(short.length).toBeLessThanOrEqual(20)
    expect(short.endsWith('file.html')).toBe(true)
  })
})

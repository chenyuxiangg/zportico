import { describe, expect, it } from 'vitest'

import { fileBadge, isHtmlPath, shortPath } from './fileKinds'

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

describe('fileBadge', () => {
  it('常见语言给短名，特殊文件名单独识别', () => {
    expect(fileBadge('web/src/lib/fileTree.ts')).toBe('TS')
    expect(fileBadge('a.TSX')).toBe('TSX')
    expect(fileBadge('.env.local')).toBe('ENV')
    expect(fileBadge('Dockerfile')).toBe('DOCK')
    expect(fileBadge('docs/report.html')).toBe('HTML')
  })

  it('未知扩展名截断，无扩展名与空值有兜底', () => {
    expect(fileBadge('a.unknownext')).toBe('UNKN')
    expect(fileBadge('LICENSE')).toBe('FILE')
    expect(fileBadge(null)).toBe('FILE')
  })
})

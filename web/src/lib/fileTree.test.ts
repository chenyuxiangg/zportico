import { describe, expect, it } from 'vitest'

import { baseName, dirName, groupByDirectory, normalizePath } from './fileTree'

const file = (path: string) => ({ path })

describe('路径工具', () => {
  it('统一分隔符并去掉 ./ 前缀与首尾斜杠', () => {
    expect(normalizePath('./src\\lib/diff.ts')).toBe('src/lib/diff.ts')
    expect(normalizePath('/web/src/')).toBe('web/src')
  })

  it('拆出目录与文件名', () => {
    expect(dirName('src/lib/diff.ts')).toBe('src/lib')
    expect(dirName('README.md')).toBe('')
    expect(baseName('src/lib/diff.ts')).toBe('diff.ts')
    expect(baseName('./README.md')).toBe('README.md')
  })
})

describe('groupByDirectory', () => {
  it('空列表返回空分组', () => {
    expect(groupByDirectory([])).toEqual([])
  })

  it('根目录单独成组且排最前，层级从目录段数算出', () => {
    const groups = groupByDirectory([
      file('src/lib/diff.ts'),
      file('README.md'),
      file('src/main.ts'),
    ])
    expect(groups.map((group) => group.dir)).toEqual(['', 'src', 'src/lib'])
    expect(groups.map((group) => group.depth)).toEqual([0, 1, 2])
    expect(groups[0].files.map((item) => item.path)).toEqual(['README.md'])
  })

  it('父目录排在子目录之前，组内按文件名排序', () => {
    const groups = groupByDirectory([
      file('web/src/b.ts'),
      file('web/src/a/z.ts'),
      file('web/src/a/a.ts'),
      file('docs/x.md'),
    ])
    expect(groups.map((group) => group.dir)).toEqual(['docs', 'web/src', 'web/src/a'])
    expect(groups[2].files.map((item) => item.path)).toEqual(['web/src/a/a.ts', 'web/src/a/z.ts'])
  })

  it('大小写不同的同名文件按完整路径兜底，顺序稳定', () => {
    const groups = groupByDirectory([file('src/B.ts'), file('src/b.ts'), file('src/a.ts')])
    expect(groups[0].files.map((item) => item.path)).toEqual(['src/a.ts', 'src/B.ts', 'src/b.ts'])
  })
})

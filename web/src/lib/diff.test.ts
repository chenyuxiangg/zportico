import { describe, expect, it } from 'vitest'

import { parseDiff } from './diff'

const SAMPLE = [
  '--- a/README.md',
  '+++ b/README.md',
  '@@ -1,2 +1,3 @@',
  ' # demo',
  '+',
  '+more',
  '-old',
].join('\n')

describe('parseDiff', () => {
  it('空 diff 返回空列表', () => {
    expect(parseDiff('')).toEqual([])
  })

  it('识别文件头、hunk、新增/删除/上下文并推进行号', () => {
    const lines = parseDiff(SAMPLE)
    expect(lines[0]).toMatchObject({ kind: 'meta', text: '--- a/README.md' })
    expect(lines[1]).toMatchObject({ kind: 'meta', text: '+++ b/README.md' })
    expect(lines[2]).toMatchObject({ kind: 'hunk' })
    expect(lines[3]).toMatchObject({ kind: 'ctx', text: '# demo', oldLine: 1, newLine: 1 })
    expect(lines[4]).toMatchObject({ kind: 'add', text: '', oldLine: null, newLine: 2 })
    expect(lines[5]).toMatchObject({ kind: 'add', text: 'more', oldLine: null, newLine: 3 })
    expect(lines[6]).toMatchObject({ kind: 'del', text: 'old', oldLine: 2, newLine: null })
  })

  it('没有 hunk 头时从第 1 行开始编号', () => {
    const lines = parseDiff(['+one', '+two'].join('\n'))
    expect(lines.map((line) => line.newLine)).toEqual([1, 2])
  })
})

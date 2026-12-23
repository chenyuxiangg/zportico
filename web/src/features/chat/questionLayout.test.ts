import { describe, expect, it } from 'vitest'

import {
  QUESTION_COLLAPSE_CHARS,
  QUESTION_COLLAPSE_LINES,
  shouldCollapseQuestion,
} from './questionLayout'

describe('shouldCollapseQuestion', () => {
  it('短问题不折叠', () => {
    expect(shouldCollapseQuestion('继续吗？')).toBe(false)
    expect(shouldCollapseQuestion('a'.repeat(QUESTION_COLLAPSE_CHARS))).toBe(false)
  })

  it('超过字符阈值的长问题折叠', () => {
    expect(shouldCollapseQuestion('这是一个很长的提问。'.repeat(40))).toBe(true)
  })

  it('300 字符无空格长串也折叠（URL / token 不能撑破抽屉）', () => {
    expect(shouldCollapseQuestion(`请看：${'x'.repeat(300)}`)).toBe(true)
  })

  it('显式换行超过 4 行时折叠', () => {
    const question = ['第一行', '第二行', '第三行', '第四行', '第五行'].join('\n')
    expect(question.length).toBeLessThan(QUESTION_COLLAPSE_CHARS)
    expect(question.split('\n').length).toBe(QUESTION_COLLAPSE_LINES + 1)
    expect(shouldCollapseQuestion(question)).toBe(true)
  })

  it('空问题不显示展开按钮', () => {
    expect(shouldCollapseQuestion('')).toBe(false)
    expect(shouldCollapseQuestion('   \n  ')).toBe(false)
  })
})

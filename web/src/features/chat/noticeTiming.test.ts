import { describe, expect, it } from 'vitest'

import { NOTICE_TIMING, holdMsForText, noticePhase } from './noticeTiming'

describe('holdMsForText', () => {
  it('短提示用基础时长，随字数递增', () => {
    expect(holdMsForText('')).toBe(NOTICE_TIMING.baseHoldMs)
    expect(holdMsForText('已请求停止')).toBe(
      NOTICE_TIMING.baseHoldMs + 5 * NOTICE_TIMING.perCharMs,
    )
    expect(holdMsForText('已请求停止')).toBeLessThan(holdMsForText('已恢复同步这一轮'))
  })

  it('长提示封顶 maxHoldMs，不会因为很长就赖着不走', () => {
    const long = '项目已同步到 d0f3e70；已有会话的 worktree 不变，新建会话使用新基线。'
    expect(holdMsForText(long)).toBeLessThanOrEqual(NOTICE_TIMING.maxHoldMs)
    expect(holdMsForText(long.repeat(10))).toBe(NOTICE_TIMING.maxHoldMs)
  })

  it('两侧空白不计入阅读时长', () => {
    expect(holdMsForText('  已恢复续行  ')).toBe(holdMsForText('已恢复续行'))
  })
})

describe('noticePhase', () => {
  const holdMs = 1000

  it('保持阶段：从出现到 holdMs 之前都是 visible', () => {
    expect(noticePhase(0, holdMs)).toBe('visible')
    expect(noticePhase(holdMs - 1, holdMs)).toBe('visible')
  })

  it('边界：正好 holdMs 开始渐隐，正好 holdMs+leaveMs 才算卸载', () => {
    expect(noticePhase(holdMs, holdMs)).toBe('leaving')
    expect(noticePhase(holdMs + NOTICE_TIMING.leaveMs - 1, holdMs)).toBe('leaving')
    expect(noticePhase(holdMs + NOTICE_TIMING.leaveMs, holdMs)).toBe('done')
  })

  it('自定义时序（测试/调试用短时长）同样成立', () => {
    const timing = { ...NOTICE_TIMING, leaveMs: 5 }
    expect(noticePhase(9, 10, timing)).toBe('visible')
    expect(noticePhase(10, 10, timing)).toBe('leaving')
    expect(noticePhase(15, 10, timing)).toBe('done')
  })

  it('默认时序满足设计规范：渐隐 ≤200ms', () => {
    expect(NOTICE_TIMING.leaveMs).toBeLessThanOrEqual(200)
  })
})

import { describe, expect, it } from 'vitest'

import {
  goalCreateNotice,
  goalResumeNotice,
  goalRoundLabel,
  goalRoundsExhausted,
  goalStripLabel,
  goalToggleLabel,
} from './goalRound'

describe('goalRoundLabel（0 = 不限）', () => {
  it('没有固定上限时显示「不限」，不显示 0/0', () => {
    expect(goalRoundLabel(0, 0)).toBe('第 0 轮（不限）')
    expect(goalRoundLabel(12, 0)).toBe('第 12 轮（不限）')
    expect(goalRoundLabel(9999, -1)).toBe('第 9999 轮（不限）')
  })

  it('显式正数上限仍显示 N/M', () => {
    expect(goalRoundLabel(0, 2)).toBe('第 0/2 轮')
    expect(goalRoundLabel(3, 40)).toBe('第 3/40 轮')
  })

  it('缺字段或非法值按不限处理', () => {
    expect(goalRoundLabel(undefined, undefined)).toBe('第 0 轮（不限）')
    expect(goalRoundLabel(Number.NaN, 0)).toBe('第 0 轮（不限）')
    expect(goalRoundLabel(-3, 5)).toBe('第 0/5 轮')
  })
})

describe('goalRoundsExhausted（0 = 永不锁死）', () => {
  it('不限轮次时永远可继续', () => {
    expect(goalRoundsExhausted(0, 0)).toBe(false)
    expect(goalRoundsExhausted(10_000, 0)).toBe(false)
  })

  it('显式上限才在额度用完时锁死', () => {
    expect(goalRoundsExhausted(1, 2)).toBe(false)
    expect(goalRoundsExhausted(2, 2)).toBe(true)
    expect(goalRoundsExhausted(3, 2)).toBe(true)
  })
})

describe('goalStripLabel（状态条上的目标行）', () => {
  it('active 显示「目标续行中」，paused 显示「目标已暂停」', () => {
    const active = {
      id: 'g1',
      revision: 3,
      objective: '做开发',
      phase: 'active' as const,
      rounds_started: 4,
      max_rounds: 0,
      blocked_reason: null,
    }
    const paused = { ...active, phase: 'paused' as const }
    expect(goalStripLabel(active)).toBe('目标续行中 · 第 4 轮（不限）')
    expect(goalStripLabel(paused)).toBe('目标已暂停 · 第 4 轮（不限）')
  })

  it('没有 goal 或 blocked/complete 不在状态条上占行', () => {
    expect(goalStripLabel(null)).toBe('')
    expect(goalStripLabel(undefined)).toBe('')
    expect(
      goalStripLabel({
        id: 'g1',
        revision: 3,
        objective: 'x',
        phase: 'blocked',
        rounds_started: 1,
        max_rounds: 2,
        blocked_reason: '用完轮次',
      }),
    ).toBe('')
  })
})

describe('goalToggleLabel（暂停续行 / 恢复续行）', () => {
  it('active 且 armed 才给「暂停续行」', () => {
    expect(goalToggleLabel(true, 'active')).toBe('暂停续行')
    expect(goalToggleLabel(false, 'active')).toBe('恢复续行')
  })

  it('paused 时即使 armed 仍为 true 也给「恢复续行」', () => {
    // cancel → pause 只改 phase、不动 armed：这时按钮必须走 resume。
    expect(goalToggleLabel(true, 'paused')).toBe('恢复续行')
    expect(goalToggleLabel(false, 'paused')).toBe('恢复续行')
  })
})

describe('goal notices', () => {
  it('创建 notice 在 0 时说不限轮次', () => {
    expect(goalCreateNotice(0)).toBe('已创建目标：不限轮次')
    expect(goalCreateNotice(undefined)).toBe('已创建目标：不限轮次')
    expect(goalCreateNotice(2)).toBe('已创建目标：第 0/2 轮')
  })

  it('恢复 notice 在 0 时说不限轮次，正数显示下一轮/上限', () => {
    expect(goalResumeNotice(3, 0)).toBe('续行已开启：第 4 轮（不限轮次）')
    expect(goalResumeNotice(0, 5)).toBe('续行已开启：第 1/5 轮')
  })
})

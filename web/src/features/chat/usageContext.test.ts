import { describe, expect, it } from 'vitest'

import { contextPercent } from './usageContext'

describe('contextPercent', () => {
  it('按最后一次上游调用的 prompt token 算百分比', () => {
    const result = contextPercent(40_000, 200_000)
    expect(result.available).toBe(true)
    expect(result.percent).toBe(20)
    expect(result.display).toBe(20)
  })

  it('分母缺失时不显示（返回不可用，而不是算出 0%）', () => {
    expect(contextPercent(1000, null).available).toBe(false)
    expect(contextPercent(1000, undefined).available).toBe(false)
    expect(contextPercent(1000, 0).available).toBe(false)
    expect(contextPercent(1000, -5).available).toBe(false)
  })

  it('分子缺失时不显示：多轮但轨迹缺失的会话宁可空着，也不编一个数', () => {
    expect(contextPercent(null, 200_000).available).toBe(false)
    expect(contextPercent(undefined, 200_000).available).toBe(false)
    expect(contextPercent(0, 200_000).available).toBe(false)
    expect(contextPercent(Number.NaN, 200_000).available).toBe(false)
  })

  it('真的溢出（> 100%）时 display 钳在 100，percent 保留真实值', () => {
    const result = contextPercent(250_000, 200_000)
    expect(result.available).toBe(true)
    expect(result.percent).toBe(125)
    expect(result.display).toBe(100)
  })

  it('小数百分比四舍五入到整数', () => {
    expect(contextPercent(1, 3).display).toBe(33)
    expect(contextPercent(2, 3).display).toBe(67)
  })
})

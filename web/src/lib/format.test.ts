import { describe, expect, it } from 'vitest'

import { formatBytes, formatCost, formatUsage } from './format'

describe('成本显示', () => {
  it('没给币种时按默认账单币种（人民币）显示', () => {
    expect(formatCost(1.234)).toBe('¥1.23')
    expect(formatCost(0)).toBe('¥0.00')
  })

  it('美元仍要显式给币种', () => {
    expect(formatCost(1.234, 'USD')).toBe('$1.23')
  })

  it('按币种换符号（CNY → ¥）', () => {
    expect(formatCost(1.234, 'CNY')).toBe('¥1.23')
    expect(formatCost(0, 'CNY')).toBe('¥0.00')
    expect(formatCost(0.0042, 'CNY')).toBe('¥0.0042')
  })

  it('缺省与未知币种不瞎猜符号', () => {
    expect(formatCost(undefined)).toBe('—')
    expect(formatCost(null)).toBe('—')
    expect(formatCost(2.5, 'XYZ')).toBe('2.50')
  })

  it('估算值带 ≈ 前缀', () => {
    expect(formatCost(0.5, 'CNY', { estimated: true })).toBe('≈¥0.50')
    expect(formatCost(0, 'CNY', { estimated: true })).toBe('≈¥0.00')
  })

  it('计量文案带上 usage 自己的币种', () => {
    expect(
      formatUsage({
        input_tokens: 1200,
        output_tokens: 30,
        cost_usd: 0.5,
        cost_currency: 'CNY',
      }),
    ).toContain('¥0.50')
  })

  it('估算用量的文案加 ≈', () => {
    const text = formatUsage({
      input_tokens: 1200,
      output_tokens: 30,
      cost_usd: 0.5,
      cost_currency: 'CNY',
      source: 'estimated',
    })
    expect(text).toContain('≈¥0.50')
  })
})

describe('文件大小', () => {
  it('B / KB / MB 三档，缺省显示占位', () => {
    expect(formatBytes(0)).toBe('0 B')
    expect(formatBytes(999)).toBe('999 B')
    expect(formatBytes(2048)).toBe('2.0 KB')
    expect(formatBytes(1536 * 1024)).toBe('1.5 MB')
    expect(formatBytes(undefined)).toBe('—')
    expect(formatBytes(null)).toBe('—')
  })
})

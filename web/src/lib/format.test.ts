import { describe, expect, it } from 'vitest'

import { formatCost, formatUsage } from './format'

describe('成本显示', () => {
  it('默认按美元显示', () => {
    expect(formatCost(1.234)).toBe('$1.23')
    expect(formatCost(0)).toBe('$0.00')
  })

  it('按币种换符号（CNY → ¥）', () => {
    expect(formatCost(1.234, 'CNY')).toBe('¥1.23')
    expect(formatCost(0, 'CNY')).toBe('¥0.00')
    expect(formatCost(0.0042, 'CNY')).toBe('¥0.0042')
  })

  it('缺省与未知币种不瞎猜符号', () => {
    expect(formatCost(undefined)).toBe('—')
    expect(formatCost(2.5, 'XYZ')).toBe('2.50')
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
})

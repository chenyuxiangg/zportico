import { describe, expect, it } from 'vitest'

import type { PricingResponse, RepriceResponse } from '../../api/types'
import {
  RATE_KEYS,
  checkDraft,
  describeReprice,
  describeRow,
  emptyRow,
  isBlankRow,
  originLabel,
  payloadChanged,
  payloadKey,
  pricingFromRows,
  rowsFromPricing,
  suggestTierVersion,
  suggestVersion,
  toPayload,
  validKey,
} from './pricingDraft'

const RATES = {
  input: 0,
  output: 0,
  cached_read: 0,
  cached_write: 0,
  cached_write_5m: 0,
  cached_write_1h: 0,
}

function response(partial: Partial<PricingResponse> = {}): PricingResponse {
  return {
    price_version: '2026-12-01',
    version: '2026-12-01',
    tier_version: '',
    currency: 'CNY',
    has_tier_rules: false,
    rows: [],
    unpriced: [],
    effective: {},
    budgets: { path: '/tmp/budgets.yaml', exists: true, pricing: {}, version: '', tier_version: '' },
    ...partial,
  }
}

describe('rowsFromPricing', () => {
  it('合并表里没覆盖的行只读，覆盖值取 budgets 而不是合并结果', () => {
    const rows = rowsFromPricing(
      response({
        effective: {
          'zhipu/glm-4.7': {
            rates: { ...RATES, input: 2, output: 8 },
            tiers: [],
            peak: null,
            origins: { input: 'builtin', output: 'builtin' },
          },
          'fake/x': {
            rates: { ...RATES, input: 1, output: 3 },
            tiers: [],
            peak: null,
            origins: { input: 'budgets', output: 'budgets' },
          },
        },
        budgets: {
          path: '/tmp/budgets.yaml',
          exists: true,
          version: '2026-12-01',
          tier_version: '',
          pricing: { 'fake/x': { input: 1, output: 3 } },
        },
      }),
    )

    const builtin = rows.find((row) => row.key === 'zhipu/glm-4.7')!
    expect(builtin.overridden).toBe(false)
    expect(builtin.rates.input).toBe('') // 没覆盖：单元格留空，保存时不会钉死
    expect(builtin.effective.input).toBe(2)

    const covered = rows.find((row) => row.key === 'fake/x')!
    expect(covered.overridden).toBe(true)
    expect(covered.rates.input).toBe('1')
    expect(covered.rates.output).toBe('3')
    expect(covered.rates.cached_read).toBe('') // 只覆盖了 input/output
  })

  it('0 要保留成 "0"（官方免费），不能变成空串（没配）', () => {
    const [row] = rowsFromPricing(
      response({
        effective: {
          'fake/free': { rates: { ...RATES }, tiers: [], peak: null, origins: {} },
        },
        budgets: {
          path: '/tmp/budgets.yaml',
          exists: true,
          version: 'v',
          tier_version: '',
          pricing: { 'fake/free': { input: 0, output: 0 } },
        },
      }),
    )
    expect(row.rates.input).toBe('0')
    expect(row.rates.cached_read).toBe('')
  })

  it('没配价的部署单独出一行，标出来且可直接补价', () => {
    const rows = rowsFromPricing(response({ unpriced: ['fake/missing'] }))
    expect(rows.map((row) => row.key)).toEqual(['fake/missing'])
    const [row] = rows
    expect(row.unpriced).toBe(true)
    expect(row.overridden).toBe(false)
    row.overridden = true
    row.rates.input = '1'
    expect(pricingFromRows(rows)).toEqual({ 'fake/missing': { input: 1 } })
  })

  it('tiers 与 peak 转成可编辑草稿', () => {
    const [row] = rowsFromPricing(
      response({
        effective: {
          'fake/t': {
            rates: { ...RATES, input: 2 },
            tiers: [{ when: { input_gte: 32768 }, output: 16 }],
            peak: { factor: 2, timezone: 'Asia/Shanghai', windows: ['09:00-12:00'], weekdays: [1, 2] },
            origins: { input: 'builtin' },
          },
        },
        budgets: {
          path: '/tmp/budgets.yaml',
          exists: true,
          version: 'v',
          tier_version: 'tier.1',
          pricing: {
            'fake/t': {
              tiers: [{ when: { input_gte: 32768 }, output: 16 }],
              peak: { factor: 2, timezone: 'Asia/Shanghai', windows: ['09:00-12:00'], weekdays: [1, 2] },
            },
          },
        },
      }),
    )
    expect(row.tiers[0].conditions.input_gte).toBe('32768')
    expect(row.tiers[0].rates.output).toBe('16')
    expect(row.tiers[0].rates.input).toBe('')
    expect(row.peak).toEqual({
      factor: '2',
      timezone: 'Asia/Shanghai',
      windows: '09:00-12:00',
      weekdays: '1,2',
      holidays: '',
    })
  })
})

describe('pricingFromRows', () => {
  it('只带覆盖行，且只带填了的字段（空单元格 = 沿用下层）', () => {
    const row = emptyRow('fake/x')
    row.rates.input = '3'
    const readonly = emptyRow('fake/y')
    readonly.overridden = false
    readonly.rates.input = '9'
    expect(pricingFromRows([row, readonly])).toEqual({ 'fake/x': { input: 3 } })
  })

  it('tiers / peak 转回结构化数据，空档位丢掉', () => {
    const row = emptyRow('fake/x')
    row.tiers = [
      {
        conditions: { input_lt: '', input_gte: '32768', output_lt: '', output_gte: '' },
        rates: { input: '', output: '16', cached_read: '', cached_write: '', cached_write_5m: '', cached_write_1h: '' },
      },
    ]
    row.peak = { factor: '2', timezone: 'Asia/Shanghai', windows: '09:00-12:00\n14:00-18:00', weekdays: '1, 3', holidays: '2026-12-25' }
    expect(pricingFromRows([row])).toEqual({
      'fake/x': {
        tiers: [{ when: { input_gte: 32768 }, output: 16 }],
        peak: {
          factor: 2,
          windows: ['09:00-12:00', '14:00-18:00'],
          timezone: 'Asia/Shanghai',
          weekdays: [1, 3],
          holidays: ['2026-12-25'],
        },
      },
    })
  })

  it('点了改价却一格没填的行整行丢掉（空覆盖 = 没有覆盖）', () => {
    const row = emptyRow('fake/x')
    expect(row.overridden).toBe(true)
    expect(pricingFromRows([row])).toEqual({})
  })

  it('空行与空键直接跳过（别让写入器报「键不合法」）', () => {
    const row = emptyRow('  ')
    row.rates.input = '5'
    expect(isBlankRow(row)).toBe(true)
    expect(pricingFromRows([row])).toEqual({})
  })
})

describe('checkDraft', () => {
  const current = { version: '2026-12-01', tierVersion: '', hasTierRules: true }

  it('改价不换版本要拦住（后端也会 400，这里先提醒）', () => {
    const row = emptyRow('fake/x')
    row.rates.input = '9'
    const problems = checkDraft([row], { version: '2026-12-01', tierVersion: '' }, current)
    expect(problems.errors[0]).toContain('必须换版本')
  })

  it('改价并填新版本通过', () => {
    const row = emptyRow('fake/x')
    row.rates.input = '9'
    const problems = checkDraft([row], { version: '2026-12-25', tierVersion: '' }, current)
    expect(problems.errors).toEqual([])
  })

  it('改 tiers 不换档位版本要拦住', () => {
    const row = emptyRow('fake/x')
    row.tiers = [
      {
        conditions: { input_lt: '', input_gte: '1', output_lt: '', output_gte: '' },
        rates: { input: '', output: '5', cached_read: '', cached_write: '', cached_write_5m: '', cached_write_1h: '' },
      },
    ]
    const problems = checkDraft([row], { version: '2026-12-25', tierVersion: '' }, current)
    expect(problems.errors.some((item) => item.includes('档位版本'))).toBe(true)
  })

  it('形状错误一次报全（负数 / 非数字 / 键 / 重复 / 高峰倍数）', () => {
    const bad = emptyRow('fake/bad')
    bad.rates.input = '-1'
    bad.rates.output = 'abc'
    const badKey = emptyRow('nope')
    badKey.rates.input = '1'
    const dup = emptyRow('fake/x')
    dup.rates.input = '1'
    const dup2 = emptyRow('fake/x')
    dup2.rates.input = '2'
    const peak = emptyRow('fake/y')
    peak.peak = { factor: '1', timezone: '', windows: 'x', weekdays: '9', holidays: 'x' }
    const problems = checkDraft(
      [bad, badKey, dup, dup2, peak],
      { version: '2026-12-25', tierVersion: '1' },
      { version: '2026-12-01', tierVersion: '', hasTierRules: false },
    )
    expect(problems.errors).toEqual(
      expect.arrayContaining(['nope 不是 provider/model', 'fake/x 重复']),
    )
    expect(problems.errors.join('\n')).toContain('不能是负数')
    expect(problems.errors.join('\n')).toContain('不是数字')
    expect(problems.errors.join('\n')).toContain('高峰倍数必须大于 1')
    expect(problems.errors.join('\n')).toContain('HH:MM-HH:MM')
    expect(problems.errors.join('\n')).toContain('星期只能是 1–7')
    expect(problems.errors.join('\n')).toContain('YYYY-MM-DD')
  })

  it('只读行不参与校验（它不写进请求体）', () => {
    const row = emptyRow('not a key')
    row.overridden = false
    expect(checkDraft([row], { version: '', tierVersion: '' }, current).errors).toEqual([])
  })
})

describe('版本建议', () => {
  it('今天没被用过就给今天，用过就加后缀', () => {
    const today = new Date()
    const iso = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}-${String(
      today.getDate(),
    ).padStart(2, '0')}`
    expect(suggestVersion('1999-01-01')).toBe(iso)
    expect(suggestVersion(iso)).toBe(`${iso}-2`)
  })

  it('数字档位版本 +1，非数字追加后缀', () => {
    expect(suggestTierVersion('3')).toBe('4')
    expect(suggestTierVersion('tier.1')).toBe('tier.1-2')
    expect(suggestTierVersion('')).toBe('1')
  })
})

describe('摘要与脏检测', () => {
  it('originLabel / describeRow / validKey', () => {
    expect(originLabel('builtin')).toBe('内置表')
    expect(originLabel('budgets')).toBe('本部署')
    expect(originLabel('plugin')).toBe('插件配置')
    expect(originLabel(undefined)).toBe('未设置')
    expect(validKey('fake/x')).toBe(true)
    expect(validKey('fake')).toBe(false)
    expect(validKey('a/b/c')).toBe(false)

    const row = emptyRow('fake/x')
    expect(describeRow(row)).toBe('全 0（免费）')
    row.effective.input = 2
    row.effective.output = 8
    expect(describeRow(row)).toBe('输入 2 · 输出 8')
  })

  it('payloadChanged 只认实际内容变化（版本号也算）', () => {
    const row = emptyRow('fake/x')
    row.rates.input = '1'
    const baseline = payloadKey([row], { version: 'v1', tierVersion: '' })
    expect(payloadChanged([row], { version: 'v1', tierVersion: '' }, baseline)).toBe(false)
    expect(payloadChanged([row], { version: 'v2', tierVersion: '' }, baseline)).toBe(true)
    const again = [{ ...row, rates: { ...row.rates, input: '2' } }]
    expect(payloadChanged(again, { version: 'v1', tierVersion: '' }, baseline)).toBe(true)
  })

  it('toPayload 不写空版本（留空 = 用原值）', () => {
    expect(toPayload([], { version: '  ', tierVersion: '' })).toEqual({ pricing: {} })
    expect(toPayload([], { version: ' 2026-12-25 ', tierVersion: '2' })).toEqual({
      pricing: {},
      version: '2026-12-25',
      tier_version: '2',
    })
  })

  it('describeReprice 分开说试算与落库，并点出没配价的条数', () => {
    const report: RepriceResponse = {
      price_version: 'v',
      currency: 'CNY',
      dry_run: true,
      scanned: 3,
      written: 0,
      unpriced_requests: 1,
      changed: 2,
      cost_before: 0.1,
      cost_after: 0.2,
      delta: 0.1,
      groups: {},
      snapshots: [],
    }
    expect(describeReprice(report)).toBe('试算 3 条：¥0.1000 → ¥0.2000；差额 +¥0.1000；1 条没配价、没算')
    expect(describeReprice({ ...report, dry_run: false, written: 2 })).toContain('落库 2 份快照')
    expect(describeReprice({ ...report, delta: 0 })).not.toContain('差额')
  })
})

describe('RATE_KEYS', () => {
  it('六个字段齐全且顺序稳定（界面列顺序与后端一致）', () => {
    expect(RATE_KEYS).toEqual([
      'input',
      'output',
      'cached_read',
      'cached_write',
      'cached_write_5m',
      'cached_write_1h',
    ])
  })
})

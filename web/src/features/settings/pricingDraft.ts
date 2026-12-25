/**
 * 「价目表」页的纯函数层：把接口数据转成可编辑草稿、把草稿转回请求体、以及
 * 提交前的本地校验与版本建议。
 *
 * 三条与钱有关的纪律都在这里落地（组件只管渲染）：
 *
 * 1. **草稿是「这份部署的覆盖」，不是「合并后的全表」**。`budgets.yaml` 的
 *    `pricing:` 是覆盖层：写在里面的字段才盖住内置表。所以已经有覆盖的行，单元格
 *    显示的是覆盖值；空单元格表示「这个字段沿用下层」。没覆盖的行默认只读，点
 *    「改价」才把生效值抄进草稿——否则一次保存会把整张内置表复制成覆盖层，
 *    以后升级内置价也不再生效。
 * 2. **改价必须换版本**。后端会拒绝「同一个 `pricing_version` 两套价」，这里提前
 *    给出建议值并做同样的检查，让人在按保存之前就知道要填什么。
 * 3. **改档位必须换 `pricing_tier_version`**。它拼进 `price_version`，规则变了而
 *    版本不变等于换了算法却说是同一份账。
 */

import type {
  PricingPeak,
  PricingRateKey,
  PricingResponse,
  PricingTier,
  PricingWritePayload,
  RepriceResponse,
} from '../../api/types'

export type RateKey = PricingRateKey

/** 单价字段的固定顺序（界面列顺序与请求体字段顺序都按它）。 */
export const RATE_KEYS: RateKey[] = [
  'input',
  'output',
  'cached_read',
  'cached_write',
  'cached_write_5m',
  'cached_write_1h',
]

export const RATE_LABELS: Record<RateKey, string> = {
  input: '输入',
  output: '输出',
  cached_read: '缓存读',
  cached_write: '缓存写',
  cached_write_5m: '写 5m',
  cached_write_1h: '写 1h',
}

/** 单价的口径说明（设置页的脚注）。 */
export const RATE_HINT = '单价口径：元 / 1M tokens；0 是「官方免费」，留空是「沿用下层」'

export type TierCondition = 'input_lt' | 'input_gte' | 'output_lt' | 'output_gte'

export const TIER_CONDITIONS: TierCondition[] = ['input_lt', 'input_gte', 'output_lt', 'output_gte']

export const TIER_CONDITION_LABELS: Record<TierCondition, string> = {
  input_lt: '输入 <',
  input_gte: '输入 ≥',
  output_lt: '输出 <',
  output_gte: '输出 ≥',
}

/** 一条长度档的草稿：条件与单价全是文本（空串 = 不限 / 沿用基础档）。 */
export interface TierDraft {
  conditions: Record<TierCondition, string>
  rates: Record<RateKey, string>
}

/** 分时档草稿：时段/星期/节假日是文本，提交前才解析。 */
export interface PeakDraft {
  factor: string
  timezone: string
  /** 每行一个 `HH:MM-HH:MM`。 */
  windows: string
  /** 逗号分隔，ISO 星期 1–7。 */
  weekdays: string
  /** 逗号或换行分隔的 `YYYY-MM-DD`。 */
  holidays: string
}

/** 一行价目表的草稿。 */
export interface PricingRowDraft {
  /** `provider/model`。 */
  key: string
  /** 这份部署是否写了覆盖（false = 只读展示合并结果）。 */
  overridden: boolean
  /** 覆盖值（`overridden` 时才有意义）；空串表示「沿用下层」。 */
  rates: Record<RateKey, string>
  /** 合并后的生效单价：界面在旁边显示「实际按 X 算」。 */
  effective: Record<RateKey, number>
  /** 每个字段最后被哪一层改写（builtin / budgets / plugin）。 */
  origins: Record<string, string>
  source: string
  tiers: TierDraft[]
  peak: PeakDraft | null
  /** 注册表里有部署但价目表里没有：这些调用记 NULL，值得提示。 */
  unpriced: boolean
}

/** 空的分时档（factor 给 1.5：等于 1 等于没配，后端会拒绝）。 */
export function emptyPeak(): PeakDraft {
  return { factor: '1.5', timezone: 'Asia/Shanghai', windows: '09:00-12:00', weekdays: '', holidays: '' }
}

export function emptyTier(): TierDraft {
  return {
    conditions: { input_lt: '', input_gte: '', output_lt: '', output_gte: '' },
    rates: {
      input: '',
      output: '',
      cached_read: '',
      cached_write: '',
      cached_write_5m: '',
      cached_write_1h: '',
    },
  }
}

export function emptyRow(key = ''): PricingRowDraft {
  return {
    key,
    overridden: true,
    rates: {
      input: '',
      output: '',
      cached_read: '',
      cached_write: '',
      cached_write_5m: '',
      cached_write_1h: '',
    },
    effective: {
      input: 0,
      output: 0,
      cached_read: 0,
      cached_write: 0,
      cached_write_5m: 0,
      cached_write_1h: 0,
    },
    origins: {},
    source: '',
    tiers: [],
    peak: null,
    unpriced: false,
  }
}

/** 数字 → 单元格文本：0 要写成 `0`（「官方免费」），不能变成空串（「没配」）。 */
function cell(value: number | undefined | null): string {
  if (value === undefined || value === null) return ''
  return String(value)
}

function tierToDraft(tier: PricingTier): TierDraft {
  const draft = emptyTier()
  for (const name of TIER_CONDITIONS) {
    const value = tier.when?.[name]
    if (value !== undefined && value !== null) draft.conditions[name] = String(value)
  }
  for (const name of RATE_KEYS) {
    const value = tier[name]
    if (value !== undefined && value !== null) draft.rates[name] = String(value)
  }
  return draft
}

function peakToDraft(peak: PricingPeak): PeakDraft {
  return {
    factor: String(peak.factor),
    timezone: peak.timezone ?? '',
    windows: (peak.windows ?? []).join('\n'),
    weekdays: (peak.weekdays ?? []).join(','),
    holidays: (peak.holidays ?? []).join(','),
  }
}

/**
 * 接口响应 → 表格草稿。
 *
 * 行的成员：合并表里的每一行 + 「有部署没配价」的型号（配上一行空覆盖，方便就地补价）。
 * 覆盖值取 `budgets.pricing`（不是合并结果），没覆盖的行显示生效值但只读。
 */
export function rowsFromPricing(pricing: PricingResponse): PricingRowDraft[] {
  const override = pricing.budgets?.pricing ?? {}
  const keys = new Set<string>([
    ...Object.keys(pricing.effective ?? {}),
    ...Object.keys(override),
    ...(pricing.unpriced ?? []),
  ])
  return [...keys].sort().map((key) => {
    const merged = pricing.effective?.[key]
    const covered = override[key] as Record<string, unknown> | undefined
    const row = emptyRow(key)
    row.overridden = covered !== undefined
    row.unpriced = !merged
    row.origins = merged?.origins ?? {}
    row.source = covered ? String(covered.source ?? merged?.source ?? '') : String(merged?.source ?? '')
    for (const name of RATE_KEYS) {
      const mergedValue = merged?.rates?.[name] ?? 0
      row.effective[name] = mergedValue
      if (covered) row.rates[name] = cell(covered[name] as number | undefined)
    }
    row.tiers = covered
      ? ((covered.tiers as PricingTier[] | undefined) ?? []).map(tierToDraft)
      : (merged?.tiers ?? []).map(tierToDraft)
    const peak = covered ? (covered.peak as PricingPeak | null | undefined) : merged?.peak
    row.peak = peak ? peakToDraft(peak) : null
    return row
  })
}

/** 单元格文本 → 数字：空串给 undefined（= 不写这个字段）。 */
function rateValue(text: string): number | undefined {
  const trimmed = text.trim()
  if (!trimmed) return undefined
  const value = Number(trimmed)
  return Number.isFinite(value) ? value : Number.NaN
}

function tierFromDraft(draft: TierDraft): PricingTier {
  const tier: PricingTier = {}
  const when: NonNullable<PricingTier['when']> = {}
  for (const name of TIER_CONDITIONS) {
    const value = Number(draft.conditions[name].trim())
    if (draft.conditions[name].trim() && Number.isFinite(value)) when[name] = value
  }
  if (Object.keys(when).length > 0) tier.when = when
  for (const name of RATE_KEYS) {
    const value = rateValue(draft.rates[name])
    if (value !== undefined && Number.isFinite(value)) tier[name] = value
  }
  return tier
}

function parseList(text: string): string[] {
  return text
    .split(/[,\n]/)
    .map((item) => item.trim())
    .filter(Boolean)
}

function peakFromDraft(draft: PeakDraft): PricingPeak {
  const peak: PricingPeak = {
    factor: Number(draft.factor.trim()),
    windows: draft.windows
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean),
  }
  if (draft.timezone.trim()) peak.timezone = draft.timezone.trim()
  const weekdays = parseList(draft.weekdays).map(Number)
  if (weekdays.length > 0) peak.weekdays = weekdays
  const holidays = parseList(draft.holidays)
  if (holidays.length > 0) peak.holidays = holidays
  return peak
}

/**
 * 草稿 → 请求体里的 `pricing` 段。
 *
 * 只带 `overridden` 的行，且只带填了的字段：空单元格 = 沿用下层，写进去会变成
 * 覆盖（把内置价钉死在当前值上）。
 *
 * 点了「改价」又一格没填的行整行丢掉：`{key: {}}` 会被写侧校验判成「至少要写一个
 * 单价」，而空覆盖的语义本来就是「没有覆盖」——留在请求体里只会换来一条莫名其妙的
 * 报错。
 */
export function pricingFromRows(rows: PricingRowDraft[]): Record<string, Record<string, unknown>> {
  const out: Record<string, Record<string, unknown>> = {}
  for (const row of rows) {
    const key = row.key.trim()
    if (!row.overridden || !key) continue
    const entry: Record<string, unknown> = {}
    for (const name of RATE_KEYS) {
      const value = rateValue(row.rates[name])
      if (value !== undefined && Number.isFinite(value)) entry[name] = value
    }
    if (row.source.trim()) entry.source = row.source.trim()
    const tiers = row.tiers.map(tierFromDraft).filter((tier) => {
      return Boolean(tier.when) || RATE_KEYS.some((name) => tier[name] !== undefined)
    })
    if (tiers.length > 0) entry.tiers = tiers
    if (row.peak) entry.peak = peakFromDraft(row.peak)
    if (Object.keys(entry).length === 0) continue
    out[key] = entry
  }
  return out
}

/** 请求体（版本号留空 = 用原值；后端会判断是否必须换）。 */
export function toPayload(
  rows: PricingRowDraft[],
  versions: { version?: string; tierVersion?: string } = {},
): PricingWritePayload {
  const payload: PricingWritePayload = { pricing: pricingFromRows(rows) }
  if (versions.version?.trim()) payload.version = versions.version.trim()
  if (versions.tierVersion?.trim()) payload.tier_version = versions.tierVersion.trim()
  return payload
}

/** 是不是空行（键都没填）：保存时直接忽略，别让写入器报「键不合法」。 */
export function isBlankRow(row: PricingRowDraft): boolean {
  return !row.key.trim()
}

/** `provider/model`：必须是两段、不带空白。 */
export function validKey(key: string): boolean {
  return /^[^\s/]+\/[^\s/]+$/.test(key.trim())
}

export interface DraftProblems {
  /** 阻止保存的问题（形状不对）。 */
  errors: string[]
  /** 只能提醒的问题（例如同版本不换号会被后端拒绝）。 */
  warnings: string[]
}

/** 这份草稿会写单价吗、会写档位规则吗（决定该填哪个版本号）。 */
export function draftWrites(rows: PricingRowDraft[]): { rates: boolean; rules: boolean } {
  let rates = false
  let rules = false
  for (const row of rows) {
    if (!row.overridden) continue
    if (RATE_KEYS.some((name) => row.rates[name].trim())) rates = true
    if (row.tiers.length > 0 || row.peak !== null) rules = true
  }
  return { rates, rules }
}

/**
 * 提交前的本地检查：与后端 `kernel/pricing.py` 同一套规则
 * （后端仍然会复核，这里只是别让人等一次往返才发现写错）。
 */
export function checkDraft(
  rows: PricingRowDraft[],
  versions: { version: string; tierVersion: string },
  current: { version: string; tierVersion: string; hasTierRules: boolean },
): DraftProblems {
  const errors: string[] = []
  const warnings: string[] = []
  const seen = new Set<string>()
  let writesRates = false
  let writesRules = false

  for (const row of rows) {
    const key = row.key.trim()
    if (!row.overridden) continue
    if (!key) {
      if (Object.values(row.rates).some((text) => text.trim())) errors.push('有一行没填型号')
      continue
    }
    if (!validKey(key)) {
      errors.push(`${key} 不是 provider/model`)
      continue
    }
    if (seen.has(key)) errors.push(`${key} 重复`)
    seen.add(key)

    for (const name of RATE_KEYS) {
      const text = row.rates[name].trim()
      if (!text) continue
      const value = Number(text)
      if (!Number.isFinite(value)) {
        errors.push(`${key} 的${RATE_LABELS[name]}不是数字：${text}`)
      } else if (value < 0) {
        errors.push(`${key} 的${RATE_LABELS[name]}不能是负数`)
      } else {
        writesRates = true
      }
    }
    for (const [index, tier] of row.tiers.entries()) {
      writesRules = true
      for (const name of TIER_CONDITIONS) {
        const text = tier.conditions[name].trim()
        if (!text) continue
        const value = Number(text)
        if (!Number.isInteger(value) || value < 0) {
          errors.push(`${key} 第 ${index + 1} 档的「${TIER_CONDITION_LABELS[name]}」必须是正整数`)
        }
      }
      const filled = Object.values(tier.rates).some((text) => text.trim())
      if (!filled) errors.push(`${key} 第 ${index + 1} 档至少要写一个单价`)
    }
    if (row.peak) {
      writesRules = true
      const factor = Number(row.peak.factor.trim())
      if (!Number.isFinite(factor) || factor <= 1) {
        errors.push(`${key} 的高峰倍数必须大于 1（等于 1 等于没配）`)
      }
      const windows = row.peak.windows
        .split('\n')
        .map((line) => line.trim())
        .filter(Boolean)
      if (windows.length === 0) errors.push(`${key} 的高峰时段至少要给一个`)
      for (const window of windows) {
        const match = /^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$/.exec(window)
        if (!match) {
          errors.push(`${key} 的高峰时段 ${window} 要写成 HH:MM-HH:MM`)
          continue
        }
        const start = Number(match[1]) * 60 + Number(match[2])
        const end = Number(match[3]) * 60 + Number(match[4])
        if (end <= start) errors.push(`${key} 的高峰时段 ${window} 终点要晚于起点`)
      }
      for (const day of parseList(row.peak.weekdays).map(Number)) {
        if (!Number.isInteger(day) || day < 1 || day > 7) {
          errors.push(`${key} 的星期只能是 1–7（周一 1 … 周日 7）`)
        }
      }
      for (const holiday of parseList(row.peak.holidays)) {
        if (!/^\d{4}-\d{2}-\d{2}$/.test(holiday)) {
          errors.push(`${key} 的节假日 ${holiday} 要写成 YYYY-MM-DD`)
        }
      }
    }
  }

  if (errors.length > 0) return { errors, warnings }

  if (writesRates && !versions.version.trim()) {
    errors.push('改价要填 price 版本（例如今天的日期）：同版本号两套价，历史账就对不上')
  } else if (writesRates && versions.version.trim() === current.version) {
    errors.push(`改了单价就必须换版本：当前还是 ${current.version}`)
  }
  if (writesRules && !versions.tierVersion.trim()) {
    errors.push('改了 tiers/peak 要填档位版本：它拼进 price_version，规则变了版本不能不变')
  } else if (writesRules && versions.tierVersion.trim() === current.tierVersion) {
    errors.push(`改了 tiers/peak 就必须换档位版本：当前还是 ${current.tierVersion || '未设置'}`)
  }
  if (writesRules && !versions.tierVersion.trim() && current.hasTierRules) {
    warnings.push('表里已有分档规则，清空档位版本会让历史账失去复现依据')
  }
  return { errors, warnings }
}

/** 有没有未保存的改动（与打开时的请求体比对）。 */
export function payloadChanged(
  rows: PricingRowDraft[],
  versions: { version: string; tierVersion: string },
  baseline: string,
): boolean {
  return JSON.stringify(toPayload(rows, versions)) !== baseline
}

/** 请求体的稳定字符串：作为「打开时」的基准。 */
export function payloadKey(
  rows: PricingRowDraft[],
  versions: { version: string; tierVersion: string },
): string {
  return JSON.stringify(toPayload(rows, versions))
}

function today(): string {
  const now = new Date()
  const month = String(now.getMonth() + 1).padStart(2, '0')
  const day = String(now.getDate()).padStart(2, '0')
  return `${now.getFullYear()}-${month}-${day}`
}

/**
 * 建议的价目表版本：今天；如果当前就是今天，加个 `-2`（同一天改两次也得是两个版本）。
 */
export function suggestVersion(current: string): string {
  const base = today()
  return current === base ? `${base}-2` : base
}

/** 建议的档位版本：纯数字就 +1，否则在后面追加 `-2`。 */
export function suggestTierVersion(current: string): string {
  const trimmed = current.trim()
  if (/^\d+$/.test(trimmed)) return String(Number(trimmed) + 1)
  return trimmed ? `${trimmed}-2` : '1'
}

/** 分层来源的中文名（界面上标「这行的 output 是 budgets.yaml 改的」）。 */
export function originLabel(origin: string | undefined): string {
  switch (origin) {
    case 'builtin':
      return '内置表'
    case 'budgets':
      return '本部署'
    case 'plugin':
      return '插件配置'
    default:
      return '未设置'
  }
}

/** 一行生效价的摘要：界面折叠时也要能看出「这行到底按什么算」。 */
export function describeRow(row: PricingRowDraft): string {
  const parts = RATE_KEYS.filter((name) => row.effective[name] !== 0).map(
    (name) => `${RATE_LABELS[name]} ${row.effective[name]}`,
  )
  if (row.tiers.length > 0) parts.push(`${row.tiers.length} 个长度档`)
  if (row.peak) parts.push(`高峰 ×${row.peak.factor}`)
  return parts.length > 0 ? parts.join(' · ') : '全 0（免费）'
}

/** 重算结果的一句话摘要（dry-run 与落库共用；失败要如实说）。 */
export function describeReprice(report: RepriceResponse): string {
  const money = (value: number) => `¥${value.toFixed(4)}`
  const head = report.dry_run
    ? `试算 ${report.scanned} 条：${money(report.cost_before)} → ${money(report.cost_after)}`
    : `重算 ${report.scanned} 条、落库 ${report.written} 份快照：${money(report.cost_before)} → ${money(report.cost_after)}`
  const parts = [head]
  if (Math.abs(report.delta) > 0.0000005) {
    parts.push(`差额 ${report.delta > 0 ? '+' : '−'}${money(Math.abs(report.delta))}`)
  }
  if (report.unpriced_requests > 0) parts.push(`${report.unpriced_requests} 条没配价、没算`)
  return parts.join('；')
}

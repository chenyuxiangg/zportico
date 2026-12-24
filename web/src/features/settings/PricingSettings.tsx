import { useEffect, useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { ApiError, api } from '../../api/client'
import type { RepriceResponse, SnapshotRow } from '../../api/types'
import { Button } from '../../components/Button'
import { formatCost } from '../../lib/format'
import {
  RATE_HINT,
  RATE_KEYS,
  RATE_LABELS,
  TIER_CONDITION_LABELS,
  TIER_CONDITIONS,
  checkDraft,
  describeReprice,
  describeRow,
  draftWrites,
  emptyPeak,
  emptyRow,
  emptyTier,
  isBlankRow,
  originLabel,
  payloadKey,
  rowsFromPricing,
  suggestTierVersion,
  suggestVersion,
  toPayload,
  type PeakDraft,
  type PricingRowDraft,
  type TierDraft,
} from './pricingDraft'

const INPUT =
  'h-8 w-full rounded-md border border-line-strong bg-surface px-2 text-13 text-ink placeholder:text-ink-3 focus:outline-none'
const MONO = `${INPUT} font-mono`
const CELL = 'h-8 w-full rounded-md border border-line bg-surface px-2 text-right text-13 text-ink tnum focus:outline-none'

interface Props {
  busy: boolean
  run: (action: () => Promise<string>) => void
  /** 编辑中的草稿：关闭设置页前要提醒。 */
  onDirtyChange?: (dirty: boolean) => void
}

/**
 * 设置页「价目表」：维护 `budgets.yaml` 的 `pricing:` 段，并做历史对账。
 *
 * 三块内容，对应三件不同的事：
 *
 * 1. **价目表**：可编辑表格。已经有覆盖的行显示覆盖值，其余行只读显示生效价——
 *    这是整页最容易做错的地方：把合并后的全表写回 `budgets.yaml`，等于把内置价
 *    钉死成覆盖层，以后升级内置价这份部署也不跟着变。
 * 2. **版本**：改价必须换 `pricing_version`，改 tiers/peak 必须换
 *    `pricing_tier_version`（它拼进 `price_version`）。后端会拒绝，这里提前提示。
 * 3. **对账**：先 dry-run 看差额，确认后再落库；快照与原账并排显示，差额一眼可见。
 */
export function PricingSettings({ busy, run, onDirtyChange }: Props) {
  const queryClient = useQueryClient()
  const pricingQuery = useQuery({ queryKey: ['pricing'], queryFn: api.pricing, retry: false })
  const snapshotsQuery = useQuery({
    queryKey: ['usage-snapshots'],
    queryFn: () => api.usageSnapshots({ limit: 50 }),
    retry: false,
  })

  const [rows, setRows] = useState<PricingRowDraft[] | null>(null)
  const [versions, setVersions] = useState({ version: '', tierVersion: '' })
  /** 打开时请求体的稳定字符串：用来判断「有没有改动」。 */
  const [baseline, setBaseline] = useState('')
  const [openKey, setOpenKey] = useState<string | null>(null)
  const [newKey, setNewKey] = useState('')
  /** 待确认的落库：先 dry-run，再让人按第二次。 */
  const [preview, setPreview] = useState<RepriceResponse | null>(null)
  const [problems, setProblems] = useState<{ errors: string[]; warnings: string[] }>({
    errors: [],
    warnings: [],
  })

  const data = pricingQuery.data

  // 快照第一次到达时填草稿；之后以用户编辑为准（轮询不覆盖本地编辑）。
  useEffect(() => {
    if (!data || rows !== null) return
    const seeded = rowsFromPricing(data)
    setRows(seeded)
    setVersions({ version: '', tierVersion: '' })
    setBaseline(payloadKey(seeded, { version: '', tierVersion: '' }))
  }, [data, rows])

  const dirty = useMemo(() => {
    if (!rows) return false
    return payloadKey(rows, versions) !== baseline
  }, [rows, versions, baseline])

  useEffect(() => {
    onDirtyChange?.(dirty)
  }, [dirty, onDirtyChange])

  if (pricingQuery.isError) {
    // 501 = 网关没有计量能力（meter.sqlite 没启动）：这不是「坏了」，是「没装」，
    // 要说清楚该去启哪个插件，而不是丢一句 request failed。
    const missing = pricingQuery.error instanceof ApiError && pricingQuery.error.status === 501
    return (
      <div className="flex flex-col gap-1">
        <p className="text-13 text-bad">读取价目表失败：{pricingQuery.error.message}</p>
        <p className="text-12 text-ink-3">
          {missing
            ? '计量插件（meter.sqlite）未启用：在 plugins 里启用它之后，价目表与对账才有数据。'
            : '价目表来自 budgets.yaml 与 meter 插件；接口不可用时先看网关日志。'}
        </p>
      </div>
    )
  }
  if (!data || !rows) return <p className="text-13 text-ink-3">读取价目表…</p>

  const current = {
    version: data.version,
    tierVersion: data.tier_version,
    hasTierRules: data.has_tier_rules,
  }
  const writes = draftWrites(rows)

  const patchRow = (index: number, patch: Partial<PricingRowDraft>) => {
    setRows((list) =>
      (list ?? []).map((row, position) => (position === index ? { ...row, ...patch } : row)),
    )
  }

  const patchTier = (rowIndex: number, tierIndex: number, patch: Partial<TierDraft>) => {
    setRows((list) =>
      (list ?? []).map((row, position) => {
        if (position !== rowIndex) return row
        return {
          ...row,
          tiers: row.tiers.map((tier, index) => (index === tierIndex ? { ...tier, ...patch } : tier)),
        }
      }),
    )
  }

  const patchPeak = (rowIndex: number, patch: Partial<PeakDraft>) => {
    setRows((list) =>
      (list ?? []).map((row, position) => {
        if (position !== rowIndex || !row.peak) return row
        return { ...row, peak: { ...row.peak, ...patch } }
      }),
    )
  }

  const save = () => {
    if (!rows) return
    const checked = checkDraft(rows, versions, current)
    setProblems(checked)
    if (checked.errors.length > 0) return
    run(async () => {
      const payload = toPayload(rows.filter((row) => !isBlankRow(row)), versions)
      const result = await api.putPricing(payload)
      const seeded = rowsFromPricing(result.pricing)
      setRows(seeded)
      setVersions({ version: '', tierVersion: '' })
      setBaseline(payloadKey(seeded, { version: '', tierVersion: '' }))
      setProblems({ errors: [], warnings: [] })
      await queryClient.invalidateQueries({ queryKey: ['pricing'] })
      const reloaded = result.applied.reloaded.length
        ? `已重载 ${result.applied.reloaded.join('、')}`
        : '未重载插件'
      const skipped = result.applied.skipped?.length
        ? `；未生效：${result.applied.skipped.join('；')}`
        : ''
      const backup = result.write.backup ? `（备份 ${result.write.backup}）` : ''
      return result.write.changed
        ? `价目表已写入 ${result.write.path}${backup}；${reloaded}${skipped}`
        : '价目表没有变化（未写入）'
    })
  }

  const reprice = (dryRun: boolean) => {
    run(async () => {
      const report = await api.repriceUsage({ dry_run: dryRun })
      setPreview(report)
      if (!dryRun) await queryClient.invalidateQueries({ queryKey: ['usage-snapshots'] })
      return describeReprice(report)
    })
  }

  return (
    <section className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-2 border-b border-line pb-2">
        <h2 className="text-15 font-semibold text-ink">价目表</h2>
        <span className="min-w-0 truncate text-12 text-ink-3" title={data.budgets.path}>
          {data.budgets.path || '未配置 budgets.yaml'}
        </span>
        <div className="ml-auto flex items-center gap-2">
          <span className="text-12 text-ink-3 tnum">
            {rows.length} 行 · {data.currency} · 生效版本{' '}
            <span className="font-mono">{data.price_version || '未设置'}</span>
          </span>
          <Button size="sm" variant="primary" disabled={busy || !dirty} onClick={save}>
            {dirty ? '保存价目表' : '无改动'}
          </Button>
        </div>
      </div>

      {data.unpriced.length > 0 ? (
        <p className="rounded-md border border-[color-mix(in_srgb,var(--ade-warn)_35%,transparent)] bg-[color-mix(in_srgb,var(--ade-warn)_6%,transparent)] px-3 py-2 text-12 text-warn">
          这些型号有部署但没配价，调用会记空金额：
          <span className="font-mono"> {data.unpriced.join('、')} </span>
          （在下面点「改价」补上，或直接新增一行）
        </p>
      ) : null}

      {problems.errors.length > 0 ? (
        <div className="rounded-md border border-[color-mix(in_srgb,var(--ade-bad)_35%,transparent)] px-3 py-2 text-12 text-bad">
          {problems.errors.map((item) => (
            <div key={item}>{item}</div>
          ))}
        </div>
      ) : null}
      {problems.warnings.length > 0 ? (
        <div className="text-12 text-warn">
          {problems.warnings.map((item) => (
            <div key={item}>{item}</div>
          ))}
        </div>
      ) : null}

      {/* 版本与档位版本：改价 / 改档位规则都必须换号 */}
      <div className="grid grid-cols-1 gap-3 rounded-[var(--radius-card)] border border-line bg-surface px-3 py-3 sm:grid-cols-2">
        <label className="flex flex-col gap-1 text-12 text-ink-3">
          <span className="flex items-center gap-2">
            price 版本{writes.rates ? <span className="text-bad">（改了价，必须换）</span> : null}
            <button
              type="button"
              className="text-12 text-ink-2 underline decoration-dotted hover:text-ink"
              onClick={() => setVersions((v) => ({ ...v, version: suggestVersion(current.version) }))}
            >
              用 {suggestVersion(current.version)}
            </button>
          </span>
          <input
            value={versions.version}
            onChange={(event) => setVersions((v) => ({ ...v, version: event.target.value }))}
            placeholder={current.version || '2026-01-01'}
            className={MONO}
            autoComplete="off"
          />
        </label>
        <label className="flex flex-col gap-1 text-12 text-ink-3">
          <span className="flex items-center gap-2">
            档位版本
            {writes.rules ? <span className="text-bad">（改了 tiers/peak，必须换）</span> : null}
            <button
              type="button"
              className="text-12 text-ink-2 underline decoration-dotted hover:text-ink"
              onClick={() =>
                setVersions((v) => ({ ...v, tierVersion: suggestTierVersion(current.tierVersion) }))
              }
            >
              用 {suggestTierVersion(current.tierVersion)}
            </button>
          </span>
          <input
            value={versions.tierVersion}
            onChange={(event) => setVersions((v) => ({ ...v, tierVersion: event.target.value }))}
            placeholder={current.tierVersion || '留空 = 表里没有档位'}
            className={MONO}
            autoComplete="off"
          />
        </label>
        <p className="text-12 text-ink-3 sm:col-span-2">
          {RATE_HINT}。价目表按<b>字段</b>覆盖内置表：只填输入价就只改输入价，其余沿用下层。
          {data.has_tier_rules ? ' 当前表含分档规则，历史账按 price_version 复现。' : ''}
        </p>
      </div>

      <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
        <div className="hidden grid-cols-[minmax(9rem,1.4fr)_repeat(6,minmax(4rem,1fr))_auto] gap-2 border-b border-line px-3 py-2 text-12 text-ink-3 sm:grid">
          <span>型号</span>
          {RATE_KEYS.map((name) => (
            <span key={name} className="text-right">
              {RATE_LABELS[name]}
            </span>
          ))}
          <span className="text-right">操作</span>
        </div>
        {rows.map((row, index) => (
          <div key={`${row.key}-${index}`} className="border-b border-line last:border-b-0">
            <div className="grid grid-cols-2 items-center gap-2 px-3 py-2 sm:grid-cols-[minmax(9rem,1.4fr)_repeat(6,minmax(4rem,1fr))_auto]">
              <div className="col-span-2 flex min-w-0 flex-col gap-0.5 sm:col-span-1">
                <span className="truncate font-mono text-13 text-ink" title={row.key}>
                  {row.key || '（未命名）'}
                </span>
                <span className="flex flex-wrap items-center gap-1 text-11 text-ink-3">
                  {row.unpriced ? (
                    <span className="rounded-full border border-line px-1.5 text-warn">未配价</span>
                  ) : null}
                  {row.overridden ? (
                    <span className="rounded-full border border-line px-1.5">本部署覆盖</span>
                  ) : (
                    <span>只读 · 生效值</span>
                  )}
                  {Object.keys(row.origins).length > 0 ? (
                    <span title={JSON.stringify(row.origins)}>
                      {originLabel(row.origins.input ?? Object.values(row.origins)[0])}
                    </span>
                  ) : null}
                </span>
              </div>
              {RATE_KEYS.map((name) => (
                <label key={name} className="flex flex-col gap-0.5">
                  <span className="text-11 text-ink-3 sm:hidden">{RATE_LABELS[name]}</span>
                  {row.overridden ? (
                    <input
                      value={row.rates[name]}
                      onChange={(event) =>
                        patchRow(index, {
                          rates: { ...row.rates, [name]: event.target.value },
                        })
                      }
                      placeholder={String(row.effective[name])}
                      inputMode="decimal"
                      aria-label={`${row.key} ${RATE_LABELS[name]}`}
                      className={CELL}
                    />
                  ) : (
                    <span className="truncate px-2 text-right text-13 text-ink-2 tnum">
                      {row.effective[name]}
                    </span>
                  )}
                </label>
              ))}
              <div className="col-span-2 flex items-center justify-end gap-1 sm:col-span-1">
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={busy}
                  onClick={() =>
                    setOpenKey(openKey === row.key ? null : row.key)
                  }
                >
                  {row.tiers.length > 0 || row.peak ? `档位 ${row.tiers.length}` : '档位'}
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={busy}
                  onClick={() => {
                    if (row.overridden) {
                      // 收回覆盖：这一行回到「沿用下层」（保存后生效）
                      patchRow(index, {
                        overridden: false,
                        rates: { ...emptyRow().rates },
                        tiers: [],
                        peak: null,
                        source: '',
                      })
                    } else {
                      // 改价：把生效值抄进草稿（之后只改想改的字段）
                      patchRow(index, {
                        overridden: true,
                        unpriced: false,
                        rates: Object.fromEntries(
                          RATE_KEYS.map((name) => [name, String(row.effective[name])]),
                        ) as PricingRowDraft['rates'],
                        tiers: row.tiers,
                        peak: row.peak,
                      })
                    }
                  }}
                >
                  {row.overridden ? '收回覆盖' : '改价'}
                </Button>
              </div>
            </div>

            {/* 折叠区：长度档 + 分时档的结构化编辑 */}
            {openKey === row.key ? (
              <div className="flex flex-col gap-3 bg-surface-2 px-3 py-3 text-12">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-ink-2">长度档（按书写顺序取第一条命中的）</span>
                  <Button
                    size="sm"
                    disabled={busy || !row.overridden}
                    onClick={() => {
                      patchRow(index, { tiers: [...row.tiers, emptyTier()] })
                    }}
                  >
                    加一档
                  </Button>
                </div>
                {row.tiers.length === 0 ? (
                  <p className="text-ink-3">没有长度档：整行按基础单价算。</p>
                ) : null}
                {row.tiers.map((tier, tierIndex) => (
                  <div
                    key={tierIndex}
                    className="flex flex-col gap-2 rounded-md border border-line bg-surface px-2 py-2"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-ink-3">第 {tierIndex + 1} 档，命中条件</span>
                      {TIER_CONDITIONS.map((name) => (
                        <label key={name} className="flex items-center gap-1 text-ink-3">
                          {TIER_CONDITION_LABELS[name]}
                          <input
                            value={tier.conditions[name]}
                            onChange={(event) =>
                              patchTier(index, tierIndex, {
                                conditions: { ...tier.conditions, [name]: event.target.value },
                              })
                            }
                            inputMode="numeric"
                            placeholder="不限"
                            disabled={!row.overridden}
                            className="h-7 w-20 rounded-md border border-line bg-surface px-2 text-right text-12 tnum focus:outline-none"
                          />
                        </label>
                      ))}
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={busy || !row.overridden}
                        className="ml-auto"
                        onClick={() =>
                          patchRow(index, {
                            tiers: row.tiers.filter((_, position) => position !== tierIndex),
                          })
                        }
                      >
                        删除这一档
                      </Button>
                    </div>
                    <div className="grid grid-cols-3 gap-2 sm:grid-cols-6">
                      {RATE_KEYS.map((name) => (
                        <label key={name} className="flex flex-col gap-0.5 text-ink-3">
                          {RATE_LABELS[name]}
                          <input
                            value={tier.rates[name]}
                            onChange={(event) =>
                              patchTier(index, tierIndex, {
                                rates: { ...tier.rates, [name]: event.target.value },
                              })
                            }
                            inputMode="decimal"
                            placeholder="沿用"
                            disabled={!row.overridden}
                            className={CELL}
                          />
                        </label>
                      ))}
                    </div>
                  </div>
                ))}

                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-ink-2">分时档（落在高峰时段整行乘倍数）</span>
                  <Button
                    size="sm"
                    disabled={busy || !row.overridden || row.peak !== null}
                    onClick={() => patchRow(index, { peak: emptyPeak() })}
                  >
                    加高峰档
                  </Button>
                  {row.peak ? (
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={busy || !row.overridden}
                      onClick={() => patchRow(index, { peak: null })}
                    >
                      去掉
                    </Button>
                  ) : null}
                </div>
                {row.peak ? (
                  <div className="grid grid-cols-1 gap-2 rounded-md border border-line bg-surface px-2 py-2 sm:grid-cols-2">
                    <label className="flex flex-col gap-0.5 text-ink-3">
                      倍数（必须大于 1）
                      <input
                        value={row.peak.factor}
                        onChange={(event) => patchPeak(index, { factor: event.target.value })}
                        inputMode="decimal"
                        disabled={!row.overridden}
                        className={CELL}
                      />
                    </label>
                    <label className="flex flex-col gap-0.5 text-ink-3">
                      时区
                      <input
                        value={row.peak.timezone}
                        onChange={(event) => patchPeak(index, { timezone: event.target.value })}
                        placeholder="Asia/Shanghai"
                        disabled={!row.overridden}
                        className={MONO}
                      />
                    </label>
                    <label className="flex flex-col gap-0.5 text-ink-3">
                      高峰时段（每行一个 HH:MM-HH:MM）
                      <textarea
                        value={row.peak.windows}
                        onChange={(event) => patchPeak(index, { windows: event.target.value })}
                        rows={2}
                        disabled={!row.overridden}
                        className="w-full rounded-md border border-line bg-surface px-2 py-1 font-mono text-12 text-ink focus:outline-none"
                      />
                    </label>
                    <div className="flex flex-col gap-2">
                      <label className="flex flex-col gap-0.5 text-ink-3">
                        星期（1–7，逗号分隔；留空 = 每天）
                        <input
                          value={row.peak.weekdays}
                          onChange={(event) => patchPeak(index, { weekdays: event.target.value })}
                          placeholder="1,2,3,4,5"
                          disabled={!row.overridden}
                          className={MONO}
                        />
                      </label>
                      <label className="flex flex-col gap-0.5 text-ink-3">
                        节假日（YYYY-MM-DD，逗号分隔；全天按闲时）
                        <input
                          value={row.peak.holidays}
                          onChange={(event) => patchPeak(index, { holidays: event.target.value })}
                          placeholder="2026-10-01"
                          disabled={!row.overridden}
                          className={MONO}
                        />
                      </label>
                    </div>
                  </div>
                ) : null}

                <label className="flex flex-col gap-0.5 text-ink-3">
                  来源说明（只给人看，例如「官方挂牌价 2026-12」）
                  <input
                    value={row.source}
                    onChange={(event) => patchRow(index, { source: event.target.value })}
                    disabled={!row.overridden}
                    className={INPUT}
                  />
                </label>
                <p className="text-11 text-ink-3">
                  生效价：{describeRow(row)}
                  {Object.keys(row.origins).length > 0
                    ? ` · 来源 ${Object.entries(row.origins)
                        .map(([field, layer]) => `${field}=${originLabel(layer)}`)
                        .join('，')}`
                    : ''}
                </p>
              </div>
            ) : null}
          </div>
        ))}

        {/* 新增一行：型号空着就不写进请求体 */}
        <div className="flex flex-wrap items-center gap-2 px-3 py-2">
          <input
            value={newKey}
            onChange={(event) => setNewKey(event.target.value)}
            placeholder="provider/model，例如 zhipu/glm-4.7"
            className={`${MONO} max-w-xs`}
            autoComplete="off"
          />
          <Button
            size="sm"
            disabled={busy || !newKey.trim()}
            onClick={() => {
              setRows((list) => [...(list ?? []), emptyRow(newKey.trim())])
              setNewKey('')
            }}
          >
            新增型号
          </Button>
          <span className="text-11 text-ink-3">
            空单元格 = 沿用下层（内置表 / 插件配置）；写 0 = 官方免费。
          </span>
        </div>
      </div>

      {/* 对账：先试算，再落库；快照与原账并排 */}
      <div className="flex flex-col gap-2 border-t border-line pt-3">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="text-14 font-semibold text-ink">历史对账</h3>
          <span className="text-12 text-ink-3">
            按当前价目表重算历史明细，另存快照；原账（usage_events）永远不改。
          </span>
          <div className="ml-auto flex items-center gap-2">
            <Button size="sm" disabled={busy} onClick={() => reprice(true)}>
              试算差额
            </Button>
            <Button
              size="sm"
              variant="secondary"
              disabled={busy || !preview}
              title={preview ? '按试算结果落库' : '先试算一次再落库'}
              onClick={() => reprice(false)}
            >
              落库快照
            </Button>
          </div>
        </div>
        {preview ? (
          <p className="text-12 text-ink-2">
            {describeReprice(preview)}
            {Object.keys(preview.groups).length > 1 ? (
              <span className="text-ink-3">
                （按原版本分组：
                {Object.entries(preview.groups)
                  .map(([version, group]) => `${version} ${group.requests} 条`)
                  .join('，')}
                ）
              </span>
            ) : null}
          </p>
        ) : (
          <p className="text-12 text-ink-3">还没试算。改完价先「试算差额」，确认了再落库。</p>
        )}

        {snapshotsQuery.isError ? (
          <p className="text-12 text-bad">读取快照失败：{snapshotsQuery.error.message}</p>
        ) : null}
        {snapshotsQuery.data ? <SnapshotTable items={snapshotsQuery.data.items} /> : null}
      </div>
    </section>
  )
}

/**
 * 快照与原账并排：同一行看「当时记了多少 / 现在算多少 / 差多少」。
 *
 * 导出成纯组件是为了能脱离 react-query 直接渲染断言（见 `PricingSettings.test.tsx`）：
 * 这张表是「改价到底影响了多少钱」的唯一界面出口，差额的正负与「明细被清理」的
 * 空值都必须显示正确，不能靠肉眼在浏览器里点。
 */
export function SnapshotTable({ items }: { items: SnapshotRow[] }) {
  if (items.length === 0) {
    return <p className="text-12 text-ink-3">还没有快照。落库一次就能在这里并排比对。</p>
  }
  return (
    <div className="overflow-x-auto rounded-[var(--radius-card)] border border-line bg-surface">
      <table className="w-full min-w-[40rem] text-12">
        <thead className="text-ink-3">
          <tr className="border-b border-line">
            <th className="px-2 py-1.5 text-left font-normal">请求</th>
            <th className="px-2 py-1.5 text-left font-normal">型号</th>
            <th className="px-2 py-1.5 text-right font-normal">原账</th>
            <th className="px-2 py-1.5 text-right font-normal">新快照</th>
            <th className="px-2 py-1.5 text-right font-normal">差额</th>
            <th className="px-2 py-1.5 text-left font-normal">版本</th>
          </tr>
        </thead>
        <tbody>
          {items.map((item) => (
            <tr key={`${item.request_id}-${item.price_version}-${item.created_at}`} className="border-b border-line last:border-b-0">
              <td className="max-w-[10rem] truncate px-2 py-1.5 font-mono text-ink-2" title={item.request_id}>
                {item.request_id}
              </td>
              <td className="max-w-[10rem] truncate px-2 py-1.5 font-mono text-ink-2">
                {item.provider && item.model ? `${item.provider}/${item.model}` : '—'}
              </td>
              <td className="px-2 py-1.5 text-right tnum text-ink-2">
                {formatCost(item.cost_before, item.cost_currency)}
              </td>
              <td className="px-2 py-1.5 text-right tnum text-ink">
                {formatCost(item.cost_usd, item.cost_currency)}
              </td>
              <td
                className={`px-2 py-1.5 text-right tnum ${
                  item.delta === null || item.delta === undefined
                    ? 'text-ink-3'
                    : item.delta > 0
                      ? 'text-bad'
                      : item.delta < 0
                        ? 'text-ok'
                        : 'text-ink-3'
                }`}
              >
                {item.delta === null || item.delta === undefined
                  ? '—'
                  : // 符号放在币种符号之前（`-¥0.01` 比 `¥-0.01` 好读）
                    `${item.delta > 0 ? '+' : item.delta < 0 ? '−' : ''}${formatCost(
                      Math.abs(item.delta),
                      item.cost_currency,
                    )}`}
              </td>
              <td className="px-2 py-1.5 font-mono text-ink-3">
                {item.price_version_before && item.price_version_before !== item.price_version
                  ? `${item.price_version_before} → ${item.price_version}`
                  : item.price_version}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

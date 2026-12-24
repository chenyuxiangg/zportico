/**
 * 对账表的渲染冒烟测试（node 环境，`renderToStaticMarkup`）。
 *
 * 这张表是「改价影响了多少钱」的唯一出口，三件事必须渲染正确：
 * 原账与新快照并排、差额带正负号、明细被清理（LEFT JOIN 落空）时显示 — 而不是 0。
 */
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import type { SnapshotRow } from '../../api/types'
import { SnapshotTable } from './PricingSettings'

function row(partial: Partial<SnapshotRow> = {}): SnapshotRow {
  return {
    request_id: 'r_1',
    price_version: '2026-12-25',
    cost_usd: 0.02,
    cost_currency: 'CNY',
    created_at: '2026-12-25T00:00:00+00:00',
    provider: 'fake',
    model: 'tiered',
    cost_before: 0.01,
    price_version_before: '2026-12-01',
    delta: 0.01,
    ...partial,
  }
}

describe('SnapshotTable', () => {
  it('没有快照时说明下一步做什么', () => {
    const html = renderToStaticMarkup(<SnapshotTable items={[]} />)
    expect(html).toContain('还没有快照')
  })

  it('并排显示原账、新快照与带正负号的差额', () => {
    const html = renderToStaticMarkup(<SnapshotTable items={[row()]} />)
    expect(html).toContain('r_1')
    expect(html).toContain('fake/tiered')
    expect(html).toContain('¥0.01') // 原账
    expect(html).toContain('¥0.02') // 新快照
    expect(html).toContain('+¥0.01') // 差额
    expect(html).toContain('2026-12-01 → 2026-12-25') // 版本变了要显示两段
  })

  it('降价显示负号，版本相同时只显示一个', () => {
    const html = renderToStaticMarkup(
      <SnapshotTable
        items={[row({ delta: -0.005, cost_usd: 0.005, price_version_before: '2026-12-25' })]}
      />,
    )
    expect(html).toContain('¥0.0050') // 小于 1 分钱保留 4 位
    expect(html).toContain('−¥0.0050') // 符号在币种前，用真正的减号
    expect(html).not.toContain('→')
  })

  it('明细被清理时原账与差额显示 —，不显示 0', () => {
    const html = renderToStaticMarkup(
      <SnapshotTable
        items={[
          row({
            provider: null,
            model: null,
            cost_before: null,
            price_version_before: null,
            delta: null,
          }),
        ]}
      />,
    )
    expect(html).toContain('—')
    // 原账 → —、差额 → —：两个空值都渲染，且没有伪造的 ¥0.00 差额
    expect(html).not.toContain('+¥0.00')
  })
})

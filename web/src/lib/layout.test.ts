import { describe, expect, it } from 'vitest'

import {
  PANEL_DEFAULT,
  PANEL_MAX,
  PANEL_MIN,
  SIDEBAR_DEFAULT,
  SIDEBAR_MAX,
  SIDEBAR_MIN,
  clampPanelWidth,
  clampSidebarWidth,
  maxPanelWidth,
  maxSidebarWidth,
} from './layout'

describe('侧栏宽度约束', () => {
  it('视口足够宽时默认值保持不变', () => {
    expect(clampSidebarWidth(SIDEBAR_DEFAULT, 1440)).toBe(SIDEBAR_DEFAULT)
    expect(clampPanelWidth(PANEL_DEFAULT, 1440)).toBe(PANEL_DEFAULT)
  })

  it('低于最小值/高于最大值时收敛', () => {
    expect(clampSidebarWidth(10, 1440)).toBe(180)
    expect(clampSidebarWidth(9999, 1440)).toBe(420)
    expect(clampPanelWidth(10, 1440)).toBe(240)
    expect(clampPanelWidth(9999, 1440)).toBe(560)
  })

  it('窄视口按另一侧宽度给正文留空间', () => {
    // 900 - 296(右栏) - 360(正文) - 12(拖拽条) = 232
    expect(clampSidebarWidth(9999, 900)).toBe(232)
    // 900 - 236(左栏) - 360(正文) - 12(拖拽条) = 292
    expect(clampPanelWidth(9999, 900)).toBe(292)
  })

  it('极窄视口仍不低于最小值', () => {
    expect(clampSidebarWidth(9999, 700)).toBe(180)
    expect(clampPanelWidth(9999, 700)).toBe(240)
  })

  it('拖动值四舍五入到整数像素', () => {
    expect(clampSidebarWidth(240.6, 1440)).toBe(241)
  })
})

describe('收起一侧后的宽度上限', () => {
  it('右栏收起（占位按 0 算）后左栏能拖到自己的最大值', () => {
    expect(maxSidebarWidth(900, 0)).toBe(SIDEBAR_MAX)
    // 收起前的同一视口只给到 232，收起后 400 不再被压回去
    expect(clampSidebarWidth(400, 900, 0)).toBe(400)
    expect(clampSidebarWidth(400, 900, PANEL_DEFAULT)).toBe(232)
  })

  it('左栏收起（占位按 0 算）后右栏能拖到自己的最大值', () => {
    expect(maxPanelWidth(1440, 0)).toBe(PANEL_MAX)
    expect(clampPanelWidth(560, 1440, 0)).toBe(560)
  })

  it('极窄视口收起一侧后仍不低于最小值', () => {
    expect(maxSidebarWidth(500, 0)).toBe(SIDEBAR_MIN)
    expect(maxPanelWidth(500, 0)).toBe(PANEL_MIN)
  })
})

import { describe, expect, it } from 'vitest'

import {
  PANEL_DEFAULT,
  SIDEBAR_DEFAULT,
  clampPanelWidth,
  clampSidebarWidth,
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

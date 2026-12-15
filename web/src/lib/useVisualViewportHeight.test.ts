import { describe, expect, it } from 'vitest'

import { appHeightFor } from './useVisualViewportHeight'

describe('appHeightFor', () => {
  it('键盘弹起（宽度不变、高度少了 300px）时收敛到可视高度', () => {
    expect(
      appHeightFor({ layoutWidth: 393, layoutHeight: 852, visualWidth: 393, visualHeight: 512 }),
    ).toBe(512)
  })

  it('键盘收起时返回 null（按 100dvh 走）', () => {
    expect(
      appHeightFor({ layoutWidth: 393, layoutHeight: 852, visualWidth: 393, visualHeight: 852 }),
    ).toBeNull()
  })

  it('地址栏伸缩的几十像素不触发', () => {
    expect(
      appHeightFor({ layoutWidth: 393, layoutHeight: 852, visualWidth: 393, visualHeight: 810 }),
    ).toBeNull()
  })

  it('双指缩放（宽度一起变）不动壳子', () => {
    expect(
      appHeightFor({ layoutWidth: 393, layoutHeight: 852, visualWidth: 197, visualHeight: 426 }),
    ).toBeNull()
  })

  it('异常小的中间帧不采纳', () => {
    expect(
      appHeightFor({ layoutWidth: 393, layoutHeight: 852, visualWidth: 393, visualHeight: 120 }),
    ).toBeNull()
  })

  it('没有 visualViewport（老浏览器）时不动', () => {
    expect(appHeightFor({ layoutWidth: 393, layoutHeight: 852 })).toBeNull()
  })
})

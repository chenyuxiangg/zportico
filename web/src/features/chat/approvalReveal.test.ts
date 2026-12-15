import { describe, expect, it } from 'vitest'

import { APPROVAL_REVEAL_PAD_PX, approvalRevealDelta } from './approvalReveal'

const viewport = { top: 143, bottom: 260 }

describe('approvalRevealDelta', () => {
  it('卡片完整落在可视区里时不动', () => {
    expect(approvalRevealDelta({ top: 160, bottom: 240 }, viewport)).toBe(0)
  })

  it('卡片下沉到折叠线以下时按底部对齐（键盘弹起的主场景）', () => {
    // 393×420 实测：卡片 243–419，可视区 143–260
    expect(approvalRevealDelta({ top: 243, bottom: 419 }, viewport)).toBe(
      419 - 260 + APPROVAL_REVEAL_PAD_PX,
    )
  })

  it('卡片比可视区还高时优先露出按钮行：滚到底，不回头找顶部', () => {
    const delta = approvalRevealDelta({ top: 0, bottom: 600 }, viewport)
    expect(delta).toBe(600 - 260 + APPROVAL_REVEAL_PAD_PX)
    // 只对齐底部，不会因为 top 越界再往回转
    expect(delta).toBeGreaterThan(0)
  })

  it('卡片在可视区上方时向上滚', () => {
    expect(approvalRevealDelta({ top: 100, bottom: 200 }, viewport)).toBe(
      100 - 143 - APPROVAL_REVEAL_PAD_PX,
    )
  })

  it('刚好压线也留出呼吸位', () => {
    const delta = approvalRevealDelta({ top: 150, bottom: 260 }, viewport)
    expect(delta).toBe(APPROVAL_REVEAL_PAD_PX)
  })

  it('pad 可关掉（贴边不算越界）', () => {
    expect(approvalRevealDelta({ top: 143, bottom: 260 }, viewport, 0)).toBe(0)
  })
})

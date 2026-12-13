import { describe, expect, it } from 'vitest'

import {
  READING_OFFSET_PX,
  STICK_THRESHOLD_PX,
  activeTurnAt,
  activeTurnIdFromOffsets,
  anchorFromOffsets,
  initialFollowState,
  isTypingTarget,
  neighbourTurnId,
  reduceFollow,
  scrollTopFromAnchor,
  shouldAutoScroll,
  showBackToLatest,
} from './turnScroll'

describe('reduceFollow', () => {
  it('在底部时保持跟随', () => {
    const state = reduceFollow(initialFollowState, { type: 'scroll', distance: 0 })
    expect(state).toEqual({ stick: true, suppress: false })
  })

  it('上滑离开底部就停止跟随', () => {
    const state = reduceFollow(initialFollowState, {
      type: 'scroll',
      distance: STICK_THRESHOLD_PX + 1,
    })
    expect(state.stick).toBe(false)
    expect(shouldAutoScroll(state)).toBe(false)
  })

  it('阈值边界仍算在底部', () => {
    const state = reduceFollow(initialFollowState, {
      type: 'scroll',
      distance: STICK_THRESHOLD_PX,
    })
    expect(state.stick).toBe(true)
  })

  it('跳转后即使滚回底部附近也保持 suppress，直到用户自己贴底', () => {
    let state = reduceFollow(initialFollowState, { type: 'jump' })
    expect(state).toEqual({ stick: false, suppress: true })

    // 跳到中间，滚动事件不该把它变回跟随
    state = reduceFollow(state, { type: 'scroll', distance: 400 })
    expect(state).toEqual({ stick: false, suppress: true })

    // 用户自己滚到最底：恢复跟随
    state = reduceFollow(state, { type: 'scroll', distance: 10 })
    expect(state).toEqual({ stick: true, suppress: false })
  })

  it('jump 之后即使还没滚动也不自动贴底', () => {
    const state = reduceFollow(initialFollowState, { type: 'jump' })
    expect(shouldAutoScroll(state)).toBe(false)
    expect(showBackToLatest(state)).toBe(true)
  })

  it('回到最新恢复跟随', () => {
    const jumped = reduceFollow(initialFollowState, { type: 'jump' })
    const state = reduceFollow(jumped, { type: 'latest' })
    expect(state).toEqual({ stick: true, suppress: false })
    expect(showBackToLatest(state)).toBe(false)
  })

  it('reset 清空（换会话）', () => {
    const jumped = reduceFollow(initialFollowState, { type: 'jump' })
    expect(reduceFollow(jumped, { type: 'reset' })).toEqual(initialFollowState)
  })

  it('手动上滑（未 jump）时也显示回到最新', () => {
    const state = reduceFollow(initialFollowState, { type: 'scroll', distance: 200 })
    expect(showBackToLatest(state)).toBe(true)
    expect(state.suppress).toBe(false)
  })
})

const offsets = [
  { turnId: 't1', top: 0 },
  { turnId: 't2', top: 400 },
  { turnId: 't3', top: 900 },
]

describe('activeTurnIdFromOffsets', () => {
  it('顶部时是第一轮', () => {
    expect(activeTurnIdFromOffsets(offsets, 0)).toBe('t1')
  })

  it('读过某轮顶部就切到那一轮', () => {
    expect(activeTurnIdFromOffsets(offsets, 400 - READING_OFFSET_PX)).toBe('t2')
    expect(activeTurnIdFromOffsets(offsets, 400 - READING_OFFSET_PX + 10)).toBe('t2')
    expect(activeTurnIdFromOffsets(offsets, 400)).toBe('t2')
  })

  it('还没到下一轮顶部时仍算上一轮', () => {
    expect(activeTurnIdFromOffsets(offsets, 880 - READING_OFFSET_PX)).toBe('t2')
  })

  it('刚好对齐阅读线（含测量误差）算作这一轮，而不是上一轮', () => {
    // 跳转把 t2 顶对齐到阅读线：scrollTop = 400 - 96
    expect(activeTurnIdFromOffsets(offsets, 400 - READING_OFFSET_PX)).toBe('t2')
    // 取整/半像素误差 1–2px 时仍算这一轮
    expect(activeTurnIdFromOffsets(offsets, 400 - READING_OFFSET_PX - 1)).toBe('t2')
    expect(activeTurnIdFromOffsets(offsets, 400 - READING_OFFSET_PX - 2)).toBe('t2')
    // 差 3px 以上就该是上一轮了
    expect(activeTurnIdFromOffsets(offsets, 400 - READING_OFFSET_PX - 3)).toBe('t1')
  })

  it('最底部是最后一轮', () => {
    expect(activeTurnIdFromOffsets(offsets, 5000)).toBe('t3')
  })

  it('没有轮时返回 null', () => {
    expect(activeTurnIdFromOffsets([], 0)).toBeNull()
  })
})

describe('activeTurnAt', () => {
  it('贴底一律算最后一轮（短轮次读完仍显示最后一轮）', () => {
    // 内容不够长：滚到底部时 96px 阅读线还停在 t2，但用户看的是 t3
    expect(activeTurnAt(offsets, 400, 0)).toBe('t3')
    expect(activeTurnAt(offsets, 400, 40)).toBe('t3')
    expect(activeTurnAt(offsets, 400, STICK_THRESHOLD_PX)).toBe('t3')
  })

  it('离开底部阈值后仍按阅读线判定', () => {
    expect(activeTurnAt(offsets, 400, STICK_THRESHOLD_PX + 1)).toBe('t2')
    expect(activeTurnAt(offsets, 0, 2000)).toBe('t1')
  })

  it('没有轮时返回 null', () => {
    expect(activeTurnAt([], 0, 0)).toBeNull()
  })
})

describe('anchorFromOffsets / scrollTopFromAnchor', () => {
  it('往返一致（误差 ≤1px，取整）', () => {
    for (const scrollTop of [0, 96, 520, 900, 2400]) {
      const anchor = anchorFromOffsets(offsets, scrollTop)
      expect(anchor).not.toBeNull()
      expect(scrollTopFromAnchor(offsets, anchor!)).toBe(scrollTop)
    }
  })

  it('顶部时锚点是第一轮 offset 0', () => {
    expect(anchorFromOffsets(offsets, 0)).toEqual({ turnId: 't1', offset: 0 })
  })

  it('阅读线已到下一轮但视口还没滚过它起点时 offset 为负', () => {
    const scrollTop = 400 - READING_OFFSET_PX + 20
    const anchor = anchorFromOffsets(offsets, scrollTop)
    expect(anchor).toEqual({ turnId: 't2', offset: -76 })
    expect(scrollTopFromAnchor(offsets, anchor!)).toBe(scrollTop)
  })

  it('该轮不存在时还原失败（换会话 / 轮被删）', () => {
    expect(scrollTopFromAnchor(offsets, { turnId: 'gone', offset: 0 })).toBeNull()
  })

  it('没有轮时算不出锚点', () => {
    expect(anchorFromOffsets([], 100)).toBeNull()
  })
})

describe('neighbourTurnId', () => {
  const turns = [{ turnId: 't1' }, { turnId: 't2' }, { turnId: 't3' }]

  it('上一轮 / 下一轮', () => {
    expect(neighbourTurnId(turns, 't2', -1)).toBe('t1')
    expect(neighbourTurnId(turns, 't2', 1)).toBe('t3')
  })

  it('边界返回 null（按钮 disabled）', () => {
    expect(neighbourTurnId(turns, 't1', -1)).toBeNull()
    expect(neighbourTurnId(turns, 't3', 1)).toBeNull()
  })

  it('还没判定出当前轮时给两端', () => {
    expect(neighbourTurnId(turns, null, -1)).toBe('t1')
    expect(neighbourTurnId(turns, null, 1)).toBe('t3')
  })

  it('当前轮不在列表里（刚换会话）时按边界处理', () => {
    expect(neighbourTurnId(turns, 'other', -1)).toBe('t1')
    expect(neighbourTurnId(turns, 'other', 1)).toBe('t3')
  })

  it('没有轮时返回 null', () => {
    expect(neighbourTurnId([], 't1', 1)).toBeNull()
  })
})

describe('isTypingTarget', () => {
  it('输入控件算打字', () => {
    expect(isTypingTarget({ tagName: 'INPUT' } as unknown as EventTarget)).toBe(true)
    expect(isTypingTarget({ tagName: 'textarea' } as unknown as EventTarget)).toBe(true)
    expect(
      isTypingTarget({ tagName: 'div', isContentEditable: true } as unknown as EventTarget),
    ).toBe(true)
  })

  it('普通元素与 null 不算', () => {
    expect(isTypingTarget({ tagName: 'DIV' } as unknown as EventTarget)).toBe(false)
    expect(isTypingTarget(null)).toBe(false)
  })
})

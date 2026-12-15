import { useEffect, type RefObject } from 'react'

import { approvalRevealDelta } from './approvalReveal'

/** 待确认卡片的标记（由 ToolCallCard 打在根节点上）。 */
export const PENDING_CARD_SELECTOR = '[data-approval-pending]'

/**
 * 把待确认的卡片滚进可视区。
 *
 * 触发时机：出现新的待确认卡片、可视高度变化（iOS 键盘弹起/收起、地址栏伸缩）。
 * 只调滚动位置，不改「是否跟随底部」——用户正在翻历史时被强行贴底更糟。
 *
 * 卡片比可视区还高（小屏 + 键盘）时对齐底部：按钮行才是要点的，标题可以让出去。
 */
export function useApprovalReveal(
  scrollRef: RefObject<HTMLDivElement | null>,
  /** 待确认卡片数量：变化即重新检查。 */
  pendingCount: number,
): void {
  useEffect(() => {
    const scroller = scrollRef.current
    if (!scroller) return

    const reveal = () => {
      const el = scrollRef.current
      if (!el) return
      const cards = el.querySelectorAll<HTMLElement>(PENDING_CARD_SELECTOR)
      if (cards.length === 0) return
      // 多个挂起时看最后一个：新出现的排在末尾
      const card = cards[cards.length - 1].getBoundingClientRect()
      const view = el.getBoundingClientRect()
      const delta = approvalRevealDelta(
        { top: card.top, bottom: card.bottom },
        { top: view.top, bottom: view.bottom },
      )
      if (delta === 0) return
      const max = Math.max(0, el.scrollHeight - el.clientHeight)
      const next = Math.min(max, Math.max(0, el.scrollTop + delta))
      if (next !== el.scrollTop) el.scrollTop = next
    }

    // 键盘动画连发多次 resize：合并到下一帧只滚一次
    let frame: number | null = null
    const schedule = () => {
      if (frame !== null) return
      frame = window.requestAnimationFrame(() => {
        frame = null
        reveal()
      })
    }

    // 等布局稳定再量；Safari 的最终布局常在 resize 之后，再补一次
    schedule()
    const timers = [window.setTimeout(reveal, 120), window.setTimeout(reveal, 320)]

    const viewport = window.visualViewport
    viewport?.addEventListener('resize', schedule)
    window.addEventListener('resize', schedule)
    window.addEventListener('orientationchange', schedule)
    return () => {
      timers.forEach((timer) => window.clearTimeout(timer))
      if (frame !== null) window.cancelAnimationFrame(frame)
      viewport?.removeEventListener('resize', schedule)
      window.removeEventListener('resize', schedule)
      window.removeEventListener('orientationchange', schedule)
    }
  }, [scrollRef, pendingCount])
}

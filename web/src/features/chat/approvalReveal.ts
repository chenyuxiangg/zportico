/**
 * 审批卡的「滚进可视区」计算。
 *
 * 为什么单独一层：iOS 键盘弹起后可视高度只剩一半，挂起审批的卡片常常整块落在
 * 折叠线以下（用户看不到「允许一次」，以为界面卡死）。这里把「要滚多少」抽成
 * 纯函数，组件只负责喂两个矩形、把返回值落到 scrollTop 上。
 */

export interface Rect {
  top: number
  bottom: number
}

/** 卡片与可视区边缘保留的呼吸位（与消息区 py-4 同量级）。 */
export const APPROVAL_REVEAL_PAD_PX = 12

/**
 * 需要滚动的像素（正数向下、负数向上）；0 表示已经完整落在可视区里。
 *
 * 卡片比可视区还高时（小屏 + 键盘弹起）优先对齐底部：
 * 「允许一次 / 本会话始终允许 / 拒绝」这一行才是用户要点的，标题可以让出去。
 */
export function approvalRevealDelta(
  card: Rect,
  viewport: Rect,
  pad: number = APPROVAL_REVEAL_PAD_PX,
): number {
  if (card.bottom > viewport.bottom - pad) {
    return Math.ceil(card.bottom - viewport.bottom + pad)
  }
  if (card.top < viewport.top + pad) {
    return Math.floor(card.top - viewport.top - pad)
  }
  return 0
}

/**
 * 对话滚动的纯逻辑：跟随 / 暂停 / 回到最新 / 当前轮判定 / 阅读锚点。
 *
 * 为什么单独一层：`MessageList` 里这段逻辑与 DOM 纠缠（scroll 事件、平滑滚动、
 * 动态高度），直接测组件成本高、容易假绿。这里把「怎么决策」抽成纯函数，
 * 组件只负责把测量值喂进来、把结果落到 DOM 上。
 */

/** 距底多少像素内算「在底部」。与既有 `[data-chat-scroll]` 判定口径一致。 */
export const STICK_THRESHOLD_PX = 80

/** 视口顶部往下多少像素算「正在读这一轮」。 */
export const READING_OFFSET_PX = 96

/**
 * 判定当前轮的容差（px）。跳转会把目标轮顶对齐到阅读线，而位置测量要取整、
 * 布局也可能差半像素；没有容差时「刚好对齐」会被判成上一轮（点下一轮不动）。
 */
export const READING_TOLERANCE_PX = 2

/** 跟随状态：stick = 有新内容就贴底；suppress = 用户主动离开了底部（跳转）。 */
export interface FollowState {
  stick: boolean
  suppress: boolean
}

export const initialFollowState: FollowState = { stick: true, suppress: false }

export type FollowEvent =
  /** 用户滚动：`distance` = scrollHeight - scrollTop - clientHeight。 */
  | { type: 'scroll'; distance: number }
  /** 跳到某一轮（用户主动离开底部）。 */
  | { type: 'jump' }
  /** 回到最新。 */
  | { type: 'latest' }
  /** 换会话 / 清空。 */
  | { type: 'reset' }

/** 跟随状态机。 */
export function reduceFollow(state: FollowState, event: FollowEvent): FollowState {
  switch (event.type) {
    case 'scroll':
      if (event.distance <= STICK_THRESHOLD_PX) return { stick: true, suppress: false }
      // 已经主动离开底部：保持离开，别把手动滚动当成"想跟"
      if (state.suppress) return state
      return { stick: false, suppress: false }
    case 'jump':
      return { stick: false, suppress: true }
    case 'latest':
      return { stick: true, suppress: false }
    case 'reset':
      return initialFollowState
    default:
      return state
  }
}

/** 新内容到达时是否应该自动贴底。 */
export function shouldAutoScroll(state: FollowState): boolean {
  return state.stick
}

/** 是否显示「回到最新」按钮：只要不在底部就显示（手动上滑也算）。 */
export function showBackToLatest(state: FollowState): boolean {
  return !state.stick
}

/** 一轮在滚动内容里的纵向位置（相对内容起点，单位 px）。 */
export interface TurnOffset {
  turnId: string
  top: number
}

/**
 * 当前正在读的是第几轮：视口阅读线上方、最靠下的那一轮。
 *
 * 跳转后目标轮顶到阅读线，所以跳转与「当前轮」判定是同一把尺子。
 */
export function activeTurnIdFromOffsets(
  offsets: TurnOffset[],
  scrollTop: number,
  readingOffset: number = READING_OFFSET_PX,
): string | null {
  if (offsets.length === 0) return null
  const line = scrollTop + readingOffset + READING_TOLERANCE_PX
  let current = offsets[0].turnId
  for (const offset of offsets) {
    if (offset.top <= line) current = offset.turnId
    else break
  }
  return current
}

/**
 * 阅读位置：哪一轮 + 相对这一轮顶部的偏移（px）。
 *
 * offset 以「这一轮顶部」为原点，可以为负——当前读到的是这一轮，但视口顶
 * 还没滚过它的起点（阅读线判定允许这样）。这样 `anchor → scrollTop` 能精确还原。
 */
export interface ReadingAnchor {
  turnId: string
  offset: number
}

/** 由当前位置算出可持久化的锚点；找不到对应轮时返回 null。 */
/**
 * 实际「正在读第几轮」：贴底时一律算最后一轮。
 *
 * 只看阅读线会在短轮次上出错——内容不多时滚到底部，96px 阅读线仍停在上一轮，
 * 顶栏计数落后（读完最后一轮却显示「第 4 / 6 轮」）。贴底=在看最新，与
 * `showBackToLatest` 的口径一致。
 */
export function activeTurnAt(
  offsets: TurnOffset[],
  scrollTop: number,
  distanceToBottom: number,
): string | null {
  if (offsets.length === 0) return null
  if (distanceToBottom <= STICK_THRESHOLD_PX) return offsets[offsets.length - 1].turnId
  return activeTurnIdFromOffsets(offsets, scrollTop)
}

export function anchorFromOffsets(
  offsets: TurnOffset[],
  scrollTop: number,
  distanceToBottom?: number,
): ReadingAnchor | null {
  const turnId =
    distanceToBottom === undefined
      ? activeTurnIdFromOffsets(offsets, scrollTop)
      : activeTurnAt(offsets, scrollTop, distanceToBottom)
  if (!turnId) return null
  const target = offsets.find((offset) => offset.turnId === turnId)
  if (!target) return null
  return { turnId, offset: Math.round(scrollTop - target.top) }
}

/** 由锚点还原 scrollTop；该轮已不存在（删轮/换会话）时返回 null。 */
export function scrollTopFromAnchor(
  offsets: TurnOffset[],
  anchor: ReadingAnchor,
): number | null {
  const target = offsets.find((offset) => offset.turnId === anchor.turnId)
  if (!target) return null
  return Math.max(0, Math.round(target.top + anchor.offset))
}

/** 上一轮 / 下一轮的 turnId（边界返回 null，按钮据此 disabled）。 */
export function neighbourTurnId(
  turns: { turnId: string }[],
  currentTurnId: string | null,
  direction: -1 | 1,
): string | null {
  if (turns.length === 0) return null
  const index = turns.findIndex((turn) => turn.turnId === currentTurnId)
  if (index === -1) {
    // 还没判定出当前轮：上一轮给第一轮，下一轮给最后一轮
    return direction === -1 ? turns[0].turnId : turns[turns.length - 1].turnId
  }
  const next = index + direction
  if (next < 0 || next >= turns.length) return null
  return turns[next].turnId
}

/** 键盘焦点是否在输入控件里（在输入框里时不要抢 Alt+↑ / g）。 */
export function isTypingTarget(target: EventTarget | null): boolean {
  if (!target || typeof (target as HTMLElement).tagName !== 'string') return false
  const element = target as HTMLElement
  const tag = element.tagName.toLowerCase()
  if (tag === 'input' || tag === 'textarea' || tag === 'select') return true
  return element.isContentEditable === true
}

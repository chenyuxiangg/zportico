/**
 * 收件箱条目的显示语义（对齐 DSH 的 inbox / steering，规格 §2.5、§8）。
 *
 * 关键点是**降级**：`next_step`（插话）只在「当前轮次还活着」时才有意义——
 * 它要在当前轮的下一个步骤边界插进去。轮次一旦结束，队列里还剩的 `next_step`
 * 就只能等下一轮了，它的实际行为已经等同于 `next_turn`。
 *
 * 以前界面一律显示「本轮结束后自动发送；插话在下一个步骤边界插进当前轮」，
 * 对已经结束的轮次完全不成立：用户以为自己的插话会插进正在跑的轮次，
 * 其实那一轮早没了。这里把「提交时的意图」和「现在的实际行为」分开表达。
 */

import type { InboxItem } from '../../api/types'

/** 这一条在**现在**会怎么被处理（不是提交时的意图）。 */
export type EffectiveTarget = 'next_turn' | 'next_step'

export interface InboxEntryView {
  item: InboxItem
  /** 提交时的意图。 */
  intended: 'next_turn' | 'next_step'
  /** 现在真正会走的路径：轮次已结束的插话降级为 next_turn。 */
  effective: EffectiveTarget
  /** 是否发生了降级（意图与现状不一致）。 */
  degraded: boolean
  /** 界面标签：`插话` / `下一轮` / `插话（本轮已结束，改为下一轮）`。 */
  label: string
  /** 是否已被某一轮领走、尚未落定（服务端会拒绝删除/改插话）。 */
  claimed: boolean
}

/**
 * 给一条收件箱条目算出显示视图。
 *
 * @param item 收件箱条目
 * @param running 当前会话是否有轮次在跑（决定插话还算不算数）
 */
export function inboxEntryView(item: InboxItem, running: boolean): InboxEntryView {
  const intended = item.target
  // 插话只有在轮次还活着时才能插进「当前轮」；否则只能等下一轮。
  const effective: EffectiveTarget =
    intended === 'next_step' && !running ? 'next_turn' : intended
  const degraded = intended !== effective
  let label: string
  if (effective === 'next_step') {
    label = '插话'
  } else if (degraded) {
    label = '插话（本轮已结束，改为下一轮）'
  } else {
    label = '下一轮'
  }
  return {
    item,
    intended,
    effective,
    degraded,
    label,
    claimed: item.state === 'claimed',
  }
}

/** 整队视图：按当前运行态算出每条的显示语义。 */
export function inboxViews(items: InboxItem[], running: boolean): InboxEntryView[] {
  return items.map((item) => inboxEntryView(item, running))
}

/**
 * 队列的一行摘要（文案直接面向用户）。
 *
 * 说清两件事：还有多少条在排队、它们会被怎么处理。有降级条目时明确提示，
 * 不能让用户以为自己插的话进了正在跑的那一轮。
 */
export function inboxSummary(items: InboxItem[], running: boolean): string {
  const views = inboxViews(items, running)
  const queued = views.filter((view) => !view.claimed).length
  const claimed = views.filter((view) => view.claimed).length
  const degraded = views.filter((view) => view.degraded).length
  const parts: string[] = [`收件箱 · 排队 ${queued} 条`]
  if (claimed > 0) parts.push(`派发中 ${claimed} 条`)
  if (degraded > 0) parts.push(`${degraded} 条插话已改为下一轮`)
  return parts.join('，')
}

/**
 * 客户端会话状态四字段（对齐 DSH 的 `SessionStatus`，规格 §2.9）。
 *
 * DSH 的会话状态不是一个布尔，而是四个正交字段：
 *
 * - `running`：服务端有轮次在跑（覆盖整个排空区间，含插话，不代表某一个 turn 打开）；
 * - `pendingInteraction`：有一次人工确认在等用户（审批），与服务端发布的是同一个对象；
 * - `completionUnread`：轮次完成了但用户还没看；
 * - `completionFailed`：轮次失败了但用户还没看。
 *
 * 拆开的原因：以前只有一个 `busy` 布尔，把「在跑」「等人确认」「跑完了没看」
 * 「跑失败了没看」挤成一位——审批挂起期间界面既不能说「正在生成」（其实在等人），
 * 也不能说「已完成」（其实没跑完），只能显示含糊的状态。四个字段各自独立变化，
 * 界面按需要组合，不必再猜。
 *
 * 这个模块是纯函数：不碰 React、不碰网络，便于单测。
 */

import type { HumanInput, ToolApproval } from '../../api/types'

export interface SessionStatus {
  running: boolean
  pendingInteraction: boolean
  /** 这次等人不是等审批，而是等一个答案（提问通道）。 */
  pendingQuestion: boolean
  completionUnread: boolean
  completionFailed: boolean
}

export const EMPTY_STATUS: SessionStatus = {
  running: false,
  pendingInteraction: false,
  /** 这次等人不是等审批，而是等一个答案（提问通道）。 */
  pendingQuestion: false,
  completionUnread: false,
  completionFailed: false,
}

/** 与状态字段相关的输入（全部可选，缺省视为「没有」）。 */
export interface StatusInput {
  /** 服务端有轮次在跑（含插话排空）。 */
  running?: boolean
  /** 这个会话上还在等人的审批记录。 */
  pendingApprovals?: ToolApproval[]
  /** 这个会话上还在等人回答的提问（等答案也是「等人」）。 */
  pendingQuestions?: HumanInput[]
  /** 最近一次轮次的结局（来自 turn/end 或 SSE end 帧）。 */
  lastOutcome?: 'completed' | 'failed' | 'cancelled' | null
  /** 用户是否已经看过最近的结局（主动标记 / 切换会话 / 滚到底）。 */
  lastOutcomeSeen?: boolean
}

/**
 * 从输入推导四字段。
 *
 * `completionUnread` 与 `completionFailed` 互斥：一轮只有一种结局，
 * 失败时归到 failed，成功才归 unread。取消不算「完成」也不算「失败」——
 * 用户自己停的，没有未读可言。
 */
export function deriveSessionStatus(input: StatusInput): SessionStatus {
  const pending = (input.pendingApprovals ?? []).filter((item) => item.status === 'pending')
  // 提问也在等人：等答案的轮次同样没在干活，只是换了一种等人方式。
  const asking = (input.pendingQuestions ?? []).filter((item) => item.status === 'pending')
  return {
    running: input.running === true,
    pendingInteraction: pending.length > 0 || asking.length > 0,
    pendingQuestion: pending.length === 0 && asking.length > 0,
    completionUnread: input.lastOutcome === 'completed' && input.lastOutcomeSeen !== true,
    completionFailed: input.lastOutcome === 'failed' && input.lastOutcomeSeen !== true,
  }
}

/**
 * 界面该显示什么「忙」状态。
 *
 * 审批挂起不算 running：轮次确实还开着，但它没在干活，在等人。
 * 这个区分就是四字段存在的理由——单靠 `running` 会把「等人确认」显示成
 * 「正在生成」，用户以为模型还在想，其实是在等你点按钮。
 */
export type BusyKind = 'none' | 'generating' | 'awaiting-approval'

export function busyKind(status: SessionStatus): BusyKind {
  if (status.pendingInteraction) return 'awaiting-approval'
  if (status.running) return 'generating'
  return 'none'
}

/** 状态的四字段里只要有一位非空，就说明这个会话「有事」。 */
export function isIdle(status: SessionStatus): boolean {
  return (
    !status.running &&
    !status.pendingInteraction &&
    !status.completionUnread &&
    !status.completionFailed
  )
}

/** 给定四字段，产出一句可直接显示的提示（有则提示，无则空串）。 */
export function statusHint(status: SessionStatus): string {
  // 等答案与等许可分开说：点的地方不一样，提示也要指对地方。
  if (status.pendingQuestion) return '等你回答这个问题'
  if (status.pendingInteraction) return '等待你确认这次工具调用'
  if (status.running) return '正在生成'
  if (status.completionFailed) return '上一轮失败了，点开看看'
  if (status.completionUnread) return '上一轮已完成'
  return ''
}

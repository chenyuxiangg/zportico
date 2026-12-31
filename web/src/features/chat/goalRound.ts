/**
 * goal 轮次的展示文案与按钮可用性。
 *
 * 后端约定 `max_rounds = 0` 表示不设固定轮次上限（由单轮预算 / 用户停止兜底）；
 * 正数才是显式可选硬上限。这里统一处理，避免界面出现
 * `0/0`、`?`，或把「继续」按钮永久锁死。
 */

import type { Goal } from '../../api/types'

function roundLimit(maxRounds: number | null | undefined): number {
  if (typeof maxRounds !== 'number' || !Number.isFinite(maxRounds)) return 0
  return Math.trunc(maxRounds)
}

/** 「第 N 轮（不限）」或「第 N/M 轮」。 */
export function goalRoundLabel(
  roundsStarted: number | null | undefined,
  maxRounds: number | null | undefined,
): string {
  const started = Math.max(0, Math.trunc(roundsStarted ?? 0) || 0)
  const limit = roundLimit(maxRounds)
  if (limit <= 0) return `第 ${started} 轮（不限）`
  return `第 ${started}/${limit} 轮`
}

/** 只有显式正数上限且额度用完才锁死「继续/恢复」；0 = 不限，永不锁。 */
export function goalRoundsExhausted(
  roundsStarted: number | null | undefined,
  maxRounds: number | null | undefined,
): boolean {
  const limit = roundLimit(maxRounds)
  if (limit <= 0) return false
  return (Math.trunc(roundsStarted ?? 0) || 0) >= limit
}

/**
 * 状态条上的目标行文案：进行中 / 已暂停。
 *
 * paused 也必须给文案（并且状态条要在 paused 时显示）——停止按钮取消 goal
 * round 会按 cancel → pause 把目标暂停，那一刻如果状态条藏起来，界面上就再也
 * 没有「继续目标 / 恢复续行」的入口了。
 */
export function goalStripLabel(goal: Goal | null | undefined): string {
  if (!goal) return ''
  if (goal.phase === 'active') {
    return `目标续行中 · ${goalRoundLabel(goal.rounds_started, goal.max_rounds)}`
  }
  if (goal.phase === 'paused') {
    return `目标已暂停 · ${goalRoundLabel(goal.rounds_started, goal.max_rounds)}`
  }
  return ''
}

/**
 * 展开区是否显示「暂停续行」开关。
 *
 * 只有 goal 处于 active 且已 armed 时，「暂停续行」才是一个独立可做的动作。
 * paused / disarmed 时「恢复」统一收敛到「继续目标」（resume + 立刻发一条消息
 * 开一轮）：单独的「恢复续行」只改 phase/armed、不会开跑，点了像没反应。
 */
export function showGoalPauseToggle(
  phase: string | null | undefined,
  armed: boolean,
): boolean {
  return phase === 'active' && armed
}

/** 创建 goal 后的 notice；0 显示「不限轮次」而不是 `0/0` 或 `?`。 */
export function goalCreateNotice(maxRounds: number | null | undefined): string {
  const limit = roundLimit(maxRounds)
  return limit > 0 ? `已创建目标：第 0/${limit} 轮` : '已创建目标：不限轮次'
}

/** 恢复/继续 goal 后的 notice。 */
export function goalResumeNotice(
  roundsStarted: number | null | undefined,
  maxRounds: number | null | undefined,
): string {
  const next = Math.max(0, Math.trunc(roundsStarted ?? 0) || 0) + 1
  const limit = roundLimit(maxRounds)
  return limit > 0
    ? `续行已开启：第 ${next}/${limit} 轮`
    : `续行已开启：第 ${next} 轮（不限轮次）`
}

/**
 * goal 轮次的展示文案与按钮可用性。
 *
 * 后端约定 `max_rounds = 0` 表示不设固定轮次上限（由停滞看门狗 / 单轮预算 /
 * 用户停止兜底）；正数才是显式可选硬上限。这里统一处理，避免界面出现
 * `0/0`、`?`，或把「继续」按钮永久锁死。
 */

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

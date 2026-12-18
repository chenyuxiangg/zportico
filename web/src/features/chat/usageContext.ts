/**
 * 「最近一轮上下文 N%」的百分比换算。
 *
 * 分母是模型窗口，分子必须是**最后一次上游调用**的 prompt token
 * （`TurnUsage.context_input_tokens`）——不是这一轮的 `input_tokens`。
 * 工具循环里每一圈都会把整段历史重新发上去，求和值可以远超窗口
 * （线上真实案例：一轮 172 圈，求和 1,200%），那不是上下文占用，是账单。
 */
export interface ContextPercent {
  /** 真实百分比（可能 > 100：请求确实会溢出）。 */
  percent: number
  /** 环与文案用的百分比：钳在 0–100。 */
  display: number
  /** 分母缺失、分子缺失或不合法时为 false —— 界面据此隐藏整个上下文块。 */
  available: boolean
}

export function contextPercent(
  contextTokens: number | null | undefined,
  contextWindow: number | null | undefined,
): ContextPercent {
  const empty: ContextPercent = { percent: 0, display: 0, available: false }
  if (typeof contextWindow !== 'number' || !Number.isFinite(contextWindow) || contextWindow <= 0) {
    return empty
  }
  if (typeof contextTokens !== 'number' || !Number.isFinite(contextTokens) || contextTokens <= 0) {
    return empty
  }
  const percent = (contextTokens / contextWindow) * 100
  return {
    percent,
    display: Math.max(0, Math.min(100, Math.round(percent))),
    available: true,
  }
}

/**
 * 顶部信息条（「项目已同步到 …」「已恢复续行」这类一次性提示）的时序。
 *
 * 以前这些提示一旦出现就一直挂着，用户得靠下一次操作把它顶掉；改成
 * 进 → 保持 → 渐隐 → 卸载。纯数值 + 纯函数放这里，组件与单测共用，
 * 不要在组件里再写一份魔法数字。
 */

export interface NoticeTiming {
  /** 最短可读时长，毫秒（短提示也不至于一闪而过） */
  baseHoldMs: number
  /** 每多一个字符多留的时间，毫秒（长提示给足阅读时间） */
  perCharMs: number
  /** 保持时长上限，毫秒（再长也不至于赖着不走） */
  maxHoldMs: number
  /** 渐隐时长，毫秒。设计规范：动效 ≤200ms，只动 opacity / transform */
  leaveMs: number
}

export const NOTICE_TIMING: NoticeTiming = {
  baseHoldMs: 3500,
  perCharMs: 60,
  maxHoldMs: 9000,
  leaveMs: 200,
}

export type NoticePhase = 'visible' | 'leaving' | 'done'

/**
 * 按字数算保持时长：短提示 3.5s，长提示最多 9s。
 *
 * 「项目已同步到 d0f3e70；已有会话的 worktree 不变，新建会话使用新基线。」这种
 * 三十多字的句子扫一遍要几秒，固定 3s 会读不完；而「已请求停止」四字留 3.5s 足够。
 */
export function holdMsForText(text: string, timing: NoticeTiming = NOTICE_TIMING): number {
  const wanted = timing.baseHoldMs + text.trim().length * timing.perCharMs
  return Math.min(wanted, timing.maxHoldMs)
}

/**
 * 给定「已显示多久」，返回该信息条现在应该处于哪个阶段。
 *
 * 组件用两段 setTimeout 推进（保持 → 渐隐 → 卸载），这里保留同一条时间线的
 * 纯函数表达：单测可以精确断言边界，组件也据此决定下一段定时器多长。
 */
export function noticePhase(
  elapsedMs: number,
  holdMs: number,
  timing: NoticeTiming = NOTICE_TIMING,
): NoticePhase {
  if (elapsedMs >= holdMs + timing.leaveMs) return 'done'
  if (elapsedMs >= holdMs) return 'leaving'
  return 'visible'
}

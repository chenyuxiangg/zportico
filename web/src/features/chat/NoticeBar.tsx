import { useEffect, useRef, useState } from 'react'

import { NOTICE_TIMING, holdMsForText, noticePhase, type NoticePhase } from './noticeTiming'

interface NoticeBarProps {
  text: string
  /** 渐隐结束后由父组件把这条提示清掉（本组件不持有提示内容） */
  onDismiss: () => void
}

/**
 * 顶部一次性提示条：渐显 → 保持几秒 → 渐隐 → 卸载。
 *
 * 以前这些提示（「项目已同步到 …」「已恢复续行」等）一出现就永久挂在那儿，
 * 只能被下一次操作顶掉，顶掉时还会「跳」一下。现在按 `noticeTiming.ts` 的时间线
 * 走，只动 opacity / transform；`prefers-reduced-motion` 下由全局规则把时长压到
 * 0.01ms，等于立即出现/消失。
 */
export function NoticeBar({ text, onDismiss }: NoticeBarProps) {
  const [phase, setPhase] = useState<NoticePhase>('visible')
  // 父组件每次渲染都会传新的箭头函数；用 ref 兜住，避免定时器被无谓重启
  const dismissRef = useRef(onDismiss)

  useEffect(() => {
    dismissRef.current = onDismiss
  }, [onDismiss])

  useEffect(() => {
    // 文案直接换掉（A → B，不经过 null）时重新计时，别沿用上一条的渐隐进度
    setPhase('visible')
    const holdMs = holdMsForText(text)
    const started = Date.now()
    let timer = 0

    const step = () => {
      const elapsed = Date.now() - started
      const next = noticePhase(elapsed, holdMs)
      setPhase(next)
      if (next === 'done') {
        dismissRef.current()
        return
      }
      const boundary = next === 'visible' ? holdMs : holdMs + NOTICE_TIMING.leaveMs
      timer = window.setTimeout(step, Math.max(0, boundary - elapsed))
    }

    // 首次调度直接落在保持阶段的末尾，中间不空转
    timer = window.setTimeout(step, holdMs)
    return () => window.clearTimeout(timer)
  }, [text])

  return (
    <div
      role="status"
      className={`ade-notice border-b border-line bg-surface-2 px-4 py-1.5 text-13 text-ok${
        phase === 'leaving' ? ' ade-notice-leaving' : ''
      }`}
    >
      {text}
    </div>
  )
}

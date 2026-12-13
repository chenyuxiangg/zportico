import { useCallback, useEffect, useRef, useState } from 'react'

import type { Message } from '../../api/types'
import { useMediaQuery } from '../../lib/useMediaQuery'
import type { StreamState } from './streamReducer'
import { turnIndexById, type TurnEntry } from './turnIndex'
import {
  activeTurnAt,
  anchorFromOffsets,
  initialFollowState,
  READING_OFFSET_PX,
  reduceFollow,
  scrollTopFromAnchor,
  type FollowState,
  type ReadingAnchor,
  type TurnOffset,
} from './turnScroll'

/** 上层要求跳到某一轮；`nonce` 变了才重新触发（同一轮可重复点）。 */
export interface TurnJumpRequest {
  turnId: string
  nonce: number
  /** 目标其实是「最新」：落到底部并恢复跟随，而不是停在最后一轮的标题上。 */
  latest?: boolean
}

interface UseTurnNavOptions {
  sessionId: string | null
  messages: Message[]
  /** 刚发出去、还没落库的用户消息。 */
  pendingUser: string | null
  stream: StreamState
  /** 轮次索引（由 buildTurnIndex 生成，与顶栏共用同一份）。 */
  turns: TurnEntry[]
  activeTurnId?: string | null
  onActiveTurnChange?: (turnId: string | null) => void
  jumpRequest?: TurnJumpRequest | null
  onJumped?: (turnId: string) => void
  onReadingAnchor?: (anchor: ReadingAnchor) => void
  /** 是否还贴着底部（「回到最新」按钮由上层按它显示）。 */
  onFollowChange?: (stick: boolean) => void
  /** 该会话上次读到的位置。 */
  restoreAnchor?: ReadingAnchor | null
}

const noop = () => {}

/**
 * 列表的滚动与轮次导航（贴近底部的跟随、跳转到某一轮、记录阅读位置）。
 *
 * 抽成 hook 是为了让 MessageList 的 JSX 保持原样：轮次能力只是往列表里
 * 加锚点与滚动行为，不该把整块渲染代码重新缩进一遍（那样和上游改动天天冲突）。
 */
export function useTurnNav({
  sessionId,
  messages,
  pendingUser,
  stream,
  turns,
  activeTurnId,
  onActiveTurnChange,
  jumpRequest,
  onJumped,
  onReadingAnchor,
  onFollowChange,
  restoreAnchor,
}: UseTurnNavOptions) {
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const followRef = useRef<FollowState>(initialFollowState)
  /** 跟随状态在 ref 里，需要一份可变 state 才能让上层重渲染（「回到最新」按钮）。 */
  const [awayFromBottom, setAwayFromBottom] = useState(!initialFollowState.stick)
  /** 跳转后不做平滑（减少动效）。 */
  /** 待校正的跳转目标：首次尺寸变化时再对一次位（Markdown 图片/表格会改高度）。 */
  const settleRef = useRef<{ turnId: string; observer: ResizeObserver | null } | null>(null)
  /** 阅读位置的节流计时器。 */
  const anchorTimerRef = useRef<number | null>(null)
  /** 减少动效时跳转用瞬时定位（ade-ui：尊重 prefers-reduced-motion）。 */
  const reduceMotion = useMediaQuery('(prefers-reduced-motion: reduce)')
  const motion: ScrollBehavior = reduceMotion ? 'auto' : 'smooth'

  // 回调走 ref：上层每次渲染传新函数也不该让这些 effect 重跑一遍
  const callbacks = useRef({ onActiveTurnChange, onJumped, onReadingAnchor, onFollowChange })
  callbacks.current = { onActiveTurnChange, onJumped, onReadingAnchor, onFollowChange }

  const turnById = useRef(turnIndexById(turns))
  turnById.current = turnIndexById(turns)

  const setFollow = useCallback((next: FollowState) => {
    followRef.current = next
    setAwayFromBottom(!next.stick)
    callbacks.current.onFollowChange?.(next.stick)
  }, [])

  /** 内容区里各轮的纵向位置（相对滚动内容起点）。 */
  const measureOffsets = useCallback((): TurnOffset[] => {
    const el = scrollRef.current
    if (!el) return []
    const base = el.getBoundingClientRect().top - el.scrollTop
    return Array.from(el.querySelectorAll<HTMLElement>('[data-turn-id]')).map((node) => ({
      turnId: node.dataset.turnId ?? '',
      top: Math.round(node.getBoundingClientRect().top - base),
    }))
  }, [])

  const scrollToBottom = useCallback((behavior: ScrollBehavior = 'auto') => {
    const el = scrollRef.current
    if (!el) return
    el.scrollTo({ top: el.scrollHeight, behavior })
  }, [])

  /** 把某一轮滚到阅读线；找不到元素就返回 false。 */
  const scrollTurnToReadingLine = useCallback(
    (turnId: string, behavior: ScrollBehavior = 'smooth'): boolean => {
      const el = scrollRef.current
      if (!el) return false
      const target = el.querySelector<HTMLElement>(`[data-turn-id="${CSS.escape(turnId)}"]`)
      if (!target) return false
      const base = el.getBoundingClientRect().top - el.scrollTop
      const top = target.getBoundingClientRect().top - base
      el.scrollTo({ top: Math.max(0, Math.round(top - READING_OFFSET_PX)), behavior })
      return true
    },
    [],
  )

  /** 跳转后 Markdown 里的图片/表格可能改高度：首次尺寸变化时再校正一次，仅一次。 */
  const settleAfterJump = useCallback(
    (turnId: string) => {
      settleRef.current?.observer?.disconnect()
      const el = scrollRef.current
      const target = el?.querySelector<HTMLElement>(`[data-turn-id="${CSS.escape(turnId)}"]`)
      if (!target || typeof ResizeObserver === 'undefined') {
        settleRef.current = null
        return
      }
      const record = { turnId, observer: null as ResizeObserver | null }
      const observer = new ResizeObserver(() => {
        observer.disconnect()
        // 期间又跳了别处：这次校正已经过期，别把视图拉回旧目标
        if (settleRef.current !== record) return
        settleRef.current = null
        scrollTurnToReadingLine(turnId, 'auto')
      })
      record.observer = observer
      observer.observe(target)
      settleRef.current = record
    },
    [scrollTurnToReadingLine],
  )

  /**
   * 打断正在进行的平滑滚动。
   *
   * 连续两次 `scrollTo({behavior:'smooth'})` 时，浏览器会让后一次接续前一次的
   * 动画，结果第二次跳转被前一次的剩余行程覆盖（连点上一轮/下一轮时可见）。
   * 先把当前位移瞬时钉住，再发起新的平滑滚动，两次跳转才互不干扰。
   */
  const abortSmoothScroll = useCallback(() => {
    const el = scrollRef.current
    if (!el) return
    el.scrollTo({ top: el.scrollTop, behavior: 'auto' })
  }, [])

  /** 跳到某一轮（用户主动离开底部，暂停跟随）。 */
  const jumpToTurn = useCallback(
    (turnId: string, behavior: ScrollBehavior = motion) => {
      setFollow(reduceFollow(followRef.current, { type: 'jump' }))
      abortSmoothScroll()
      if (!scrollTurnToReadingLine(turnId, behavior)) return
      callbacks.current.onActiveTurnChange?.(turnId)
      settleAfterJump(turnId)
    },
    [abortSmoothScroll, motion, scrollTurnToReadingLine, setFollow, settleAfterJump],
  )

  /** 回到最新（恢复跟随）。 */
  const backToLatest = useCallback(() => {
    setFollow(reduceFollow(followRef.current, { type: 'latest' }))
    settleRef.current?.observer?.disconnect()
    settleRef.current = null
    scrollToBottom(motion)
    callbacks.current.onActiveTurnChange?.(turns.length > 0 ? turns[turns.length - 1].turnId : null)
  }, [motion, scrollToBottom, setFollow, turns])

  // 换会话：清跟随状态与待校正观察；有上次读到的位置就回到那里，否则回最新
  const restorePendingRef = useRef<ReadingAnchor | null>(null)
  useEffect(() => {
    settleRef.current?.observer?.disconnect()
    settleRef.current = null
    setFollow(initialFollowState)
    restorePendingRef.current = restoreAnchor ?? null
    if (!restoreAnchor) scrollToBottom()
    // 只在换会话时跑：restoreAnchor 是那一刻的快照
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId])

  // 消息到了再还原阅读位置；锚点里的轮不在了就落回最新
  useEffect(() => {
    const anchor = restorePendingRef.current
    if (!anchor) return
    if (turns.length === 0) return
    restorePendingRef.current = null
    const el = scrollRef.current
    if (!el) return
    const top = scrollTopFromAnchor(measureOffsets(), anchor)
    if (top === null) {
      scrollToBottom()
      return
    }
    el.scrollTop = top
    setFollow(reduceFollow(followRef.current, { type: 'jump' }))
    // turn 数量变化表示消息首次到位；只还原一次
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [turns.length, sessionId])

  // 新消息或流式增量：只有本来就在底部时才跟随，避免打断阅读历史
  useEffect(() => {
    if (followRef.current.stick) scrollToBottom()
    // 内容高度变了，当前轮的几何位置也就变了：下一帧重算一次当前轮与阅读锚点，
    // 否则顶栏计数会停在上一轮，要等用户手动滚一下才更新。
    syncReadingPositionRef.current()
  }, [messages.length, stream.text, stream.reasoning, stream.status, scrollToBottom])

  // 只在“刚发出用户消息”这一刻拉到底；之后用户上滑不再被每帧重置
  useEffect(() => {
    if (!pendingUser) return
    setFollow(reduceFollow(followRef.current, { type: 'latest' }))
    scrollToBottom()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pendingUser])

  // 上层发来的跳转请求：nonce 变化才执行（同一轮可以反复点）
  const lastJumpNonceRef = useRef(0)
  useEffect(() => {
    if (!jumpRequest) return
    if (jumpRequest.nonce === lastJumpNonceRef.current) return
    lastJumpNonceRef.current = jumpRequest.nonce
    // 「最新」= 底部 + 恢复跟随；普通跳转停在那一轮的开头并暂停跟随
    if (jumpRequest.latest) backToLatest()
    else jumpToTurn(jumpRequest.turnId)
    callbacks.current.onJumped?.(jumpRequest.turnId)
  }, [jumpRequest, jumpToTurn, backToLatest])

  // 组件卸载时收掉观察器与计时器
  useEffect(
    () => () => {
      settleRef.current?.observer?.disconnect()
      if (anchorTimerRef.current !== null) window.clearTimeout(anchorTimerRef.current)
    },
    [],
  )

  /** 一帧后按当前滚动位置重算「正在读第几轮」，并写入阅读锚点。 */
  const syncReadingPositionRef = useRef(noop)
  syncReadingPositionRef.current = () => {
    requestAnimationFrame(() => {
      const el = scrollRef.current
      if (!el) return
      const offsets = measureOffsets()
      const distance = el.scrollHeight - el.scrollTop - el.clientHeight
      const current = activeTurnAt(offsets, el.scrollTop, distance)
      if (current) callbacks.current.onActiveTurnChange?.(current)
      const anchor = anchorFromOffsets(offsets, el.scrollTop, distance)
      if (anchor) callbacks.current.onReadingAnchor?.(anchor)
    })
  }

  /** 滚动：更新跟随状态、当前轮，并节流保存阅读位置。 */
  const handleScroll = useCallback(() => {
    const el = scrollRef.current
    if (!el) return
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight
    const next = reduceFollow(followRef.current, { type: 'scroll', distance })
    if (next.stick !== followRef.current.stick) setFollow(next)
    else followRef.current = next

    const offsets = measureOffsets()
    const current = activeTurnAt(offsets, el.scrollTop, distance)
    if (current && current !== activeTurnId) callbacks.current.onActiveTurnChange?.(current)

    const report = callbacks.current.onReadingAnchor
    if (!report) return
    if (anchorTimerRef.current !== null) window.clearTimeout(anchorTimerRef.current)
    anchorTimerRef.current = window.setTimeout(() => {
      anchorTimerRef.current = null
      const anchor = anchorFromOffsets(offsets, el.scrollTop, distance)
      if (anchor) report(anchor)
    }, 250)
  }, [activeTurnId, measureOffsets, setFollow])

  return { scrollRef, handleScroll, turnById: turnById.current, backToLatest, awayFromBottom }
}

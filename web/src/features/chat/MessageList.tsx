import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'

import type { ApprovalDecision, Message, ToolApproval } from '../../api/types'
import { formatTime } from '../../lib/format'
import { useMediaQuery } from '../../lib/useMediaQuery'
import { Markdown } from '../../components/Markdown'
import { ErrorBar } from './ErrorBar'
import { MessageBubble, isRenderable } from './MessageBubble'
import { ReasoningBlock } from './ReasoningBlock'
import { ToolCallCard } from './ToolCallCard'
import { callIdOf, pairToolResults } from './toolItems'
import { UsageBadge } from './UsageBadge'
import type { StreamState } from './streamReducer'
import { turnIndexById, type TurnEntry } from './turnIndex'
import {
  initialFollowState,
  reduceFollow,
  anchorFromOffsets,
  activeTurnIdFromOffsets,
  scrollTopFromAnchor,
  READING_OFFSET_PX,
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

interface MessageListProps {
  sessionId: string | null
  messages: Message[]
  /** 刚发出去、还没落库的用户消息。 */
  pendingUser: string | null
  /** 正在生成的那条助手消息。 */
  stream: StreamState
  onRetry?: () => void
  /** 对挂起的工具调用做决定。 */
  onDecideTool?: (callId: string, decision: ApprovalDecision) => void
  /** 正在提交决定。 */
  decidingTool?: boolean
  /** 还在等确认的 call_id（刷新后历史里的卡片也要能批准）。 */
  pendingCallIds?: Set<string>
  /** 服务端 pending 审批记录：即使消息里没有对应 function_call，也要显示卡片。 */
  pendingApprovals?: ToolApproval[]
  /** 轮次索引（由 buildTurnIndex 生成，顶栏与分隔线共用同一份）。 */
  turns: TurnEntry[]
  /** 当前正在读的轮。 */
  activeTurnId?: string | null
  onActiveTurnChange?: (turnId: string | null) => void
  /** 跳转请求（非空且 nonce 变化时执行）。 */
  jumpRequest?: TurnJumpRequest | null
  /** 跳转完成（成功与否都回调，用于清掉 pending 状态）。 */
  onJumped?: (turnId: string) => void
  /** 阅读位置变化（节流后回调，用于刷新后回到原处）。 */
  onReadingAnchor?: (anchor: ReadingAnchor) => void
  /** 该会话上次读到的位置。 */
  restoreAnchor?: ReadingAnchor | null
  /** 右缘轮次轨（桌面）；由上层组装，列表只负责放进滚动容器旁。 */
  rail?: ReactNode
}

const TOOL_ACTIVITY: Record<string, string> = {
  bash: '执行 bash',
  read: '读取文件',
  glob: '查找文件',
  grep: '搜索代码',
  write: '写入文件',
  edit: '修改文件',
  git_push: '推送代码',
  skill: '加载技能',
  now: '读取时间',
  echo: '调用工具',
  read_text_file: '读取文件',
}

function toolActivity(name: string): string {
  return TOOL_ACTIVITY[name] ?? `调用 ${name || '工具'}`
}

function formatElapsed(seconds: number): string {
  if (seconds < 60) return `${seconds}s`
  return `${Math.floor(seconds / 60)}m ${String(seconds % 60).padStart(2, '0')}s`
}

/** 第几轮：按出现顺序数 turn_id（首次出现即一轮）。 */
function turnNumber(messages: Message[], turnId: string | null | undefined): number {
  if (!turnId) return 0
  const seen: string[] = []
  for (const message of messages) {
    if (message.turn_id && !seen.includes(message.turn_id)) seen.push(message.turn_id)
    if (message.turn_id === turnId) break
  }
  return Math.max(1, seen.indexOf(turnId) + 1)
}

/** 中间的消息流。 */
export function MessageList({
  sessionId,
  messages,
  pendingUser,
  stream,
  onRetry,
  onDecideTool,
  decidingTool,
  pendingCallIds,
  pendingApprovals,
  turns,
  activeTurnId,
  onActiveTurnChange,
  jumpRequest,
  onJumped,
  onReadingAnchor,
  restoreAnchor,
  rail,
}: MessageListProps) {
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const followRef = useRef<FollowState>(initialFollowState)
  const startedAtRef = useRef<number | null>(null)
  const [elapsed, setElapsed] = useState(0)
  /** 是否显示「回到最新」（跟随状态是 ref，需要一份可变状态驱动渲染）。 */
  const [awayFromBottom, setAwayFromBottom] = useState(false)
  /** 待校正的跳转目标：首次尺寸变化时再对一次位（Markdown 图片/表格会改高度）。 */
  const settleRef = useRef<{ turnId: string; observer: ResizeObserver | null } | null>(null)
  /** 阅读位置的节流计时器。 */
  const anchorTimerRef = useRef<number | null>(null)
  /** 减少动效时跳转用瞬时定位（ade-ui：尊重 prefers-reduced-motion）。 */
  const reduceMotion = useMediaQuery('(prefers-reduced-motion: reduce)')
  const motion: ScrollBehavior = reduceMotion ? 'auto' : 'smooth'

  // 生成期间每秒更新活动计时；结束/失败后归零
  useEffect(() => {
    if (stream.status !== 'streaming') {
      startedAtRef.current = null
      setElapsed(0)
      return
    }
    if (startedAtRef.current === null) startedAtRef.current = Date.now()
    const tick = () => setElapsed(Math.floor((Date.now() - (startedAtRef.current ?? Date.now())) / 1000))
    tick()
    const timer = window.setInterval(tick, 1000)
    return () => window.clearInterval(timer)
  }, [stream.status])

  const runningTools = stream.tools.filter((tool) => tool.status === 'running')
  const waitingTools = stream.tools.filter((tool) => tool.awaitingApproval)
  const activity =
    runningTools.length > 1
      ? `正在执行 ${runningTools.length} 个工具…`
      : runningTools.length === 1
        ? `正在${toolActivity(runningTools[0].name)}…`
        : waitingTools.length > 0
          ? '等待工具确认…'
          : '正在思考…'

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

  const turnById = useMemo(() => turnIndexById(turns), [turns])

  const setFollow = (next: FollowState) => {
    followRef.current = next
    setAwayFromBottom(!next.stick)
  }

  const scrollToBottom = (behavior: ScrollBehavior = 'auto') => {
    const el = scrollRef.current
    if (!el) return
    el.scrollTo({ top: el.scrollHeight, behavior })
  }

  /** 把某一轮滚到阅读线；找不到元素就返回 false。 */
  const scrollTurnToReadingLine = (turnId: string, behavior: ScrollBehavior = 'smooth'): boolean => {
    const el = scrollRef.current
    if (!el) return false
    const target = el.querySelector<HTMLElement>(`[data-turn-id="${CSS.escape(turnId)}"]`)
    if (!target) return false
    const base = el.getBoundingClientRect().top - el.scrollTop
    const top = target.getBoundingClientRect().top - base
    el.scrollTo({ top: Math.max(0, Math.round(top - READING_OFFSET_PX)), behavior })
    return true
  }

  /** 跳转后 Markdown 里的图片/表格可能改高度：首次尺寸变化时再校正一次，仅一次。 */
  const settleAfterJump = (turnId: string) => {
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
  }

  /**
   * 打断正在进行的平滑滚动。
   *
   * 连续两次 `scrollTo({behavior:'smooth'})` 时，浏览器会让后一次接续前一次的
   * 动画，结果第二次跳转被前一次的剩余行程覆盖（连点上一轮/下一轮时可见）。
   * 先把当前位移瞬时钉住，再发起新的平滑滚动，两次跳转才互不干扰。
   */
  const abortSmoothScroll = () => {
    const el = scrollRef.current
    if (!el) return
    el.scrollTo({ top: el.scrollTop, behavior: 'auto' })
  }

  /** 跳到某一轮（用户主动离开底部，暂停跟随）。 */
  const jumpToTurn = useCallback(
    (turnId: string, behavior: ScrollBehavior = motion) => {
      setFollow(reduceFollow(followRef.current, { type: 'jump' }))
      abortSmoothScroll()
      if (!scrollTurnToReadingLine(turnId, behavior)) return
      onActiveTurnChange?.(turnId)
      settleAfterJump(turnId)
    },
    // scrollTurnToReadingLine / settleAfterJump 只读 ref，无需进依赖
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [onActiveTurnChange, motion],
  )

  /** 回到最新（恢复跟随）。 */
  const backToLatest = useCallback(() => {
    setFollow(reduceFollow(followRef.current, { type: 'latest' }))
    settleRef.current?.observer?.disconnect()
    settleRef.current = null
    scrollToBottom(motion)
    onActiveTurnChange?.(turns.length > 0 ? turns[turns.length - 1].turnId : null)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [onActiveTurnChange, turns, motion])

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
  }, [messages.length, stream.text, stream.reasoning, stream.status])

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
    onJumped?.(jumpRequest.turnId)
  }, [jumpRequest, jumpToTurn, backToLatest, onJumped])

  // 组件卸载时收掉观察器与计时器
  useEffect(
    () => () => {
      settleRef.current?.observer?.disconnect()
      if (anchorTimerRef.current !== null) window.clearTimeout(anchorTimerRef.current)
    },
    [],
  )

  /** 一帧后按当前滚动位置重算「正在读第几轮」，并写入阅读锚点。 */
  const syncReadingPositionRef = useRef(() => {})
  syncReadingPositionRef.current = () => {
    requestAnimationFrame(() => {
      const el = scrollRef.current
      if (!el) return
      const offsets = measureOffsets()
      const current = activeTurnIdFromOffsets(offsets, el.scrollTop)
      if (current) onActiveTurnChange?.(current)
      const anchor = anchorFromOffsets(offsets, el.scrollTop)
      if (anchor) onReadingAnchor?.(anchor)
    })
  }

  /** 滚动：更新跟随状态、当前轮，并节流保存阅读位置。 */
  const handleScroll = () => {
    const el = scrollRef.current
    if (!el) return
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight
    const next = reduceFollow(followRef.current, { type: 'scroll', distance })
    if (next.stick !== followRef.current.stick) setFollow(next)
    else followRef.current = next

    const offsets = measureOffsets()
    const current = activeTurnIdFromOffsets(offsets, el.scrollTop)
    if (current && current !== activeTurnId) onActiveTurnChange?.(current)

    if (!onReadingAnchor) return
    if (anchorTimerRef.current !== null) window.clearTimeout(anchorTimerRef.current)
    anchorTimerRef.current = window.setTimeout(() => {
      anchorTimerRef.current = null
      const anchor = anchorFromOffsets(offsets, el.scrollTop)
      if (anchor) onReadingAnchor(anchor)
    }, 250)
  }

  const empty = messages.length === 0 && !pendingUser && stream.status === 'idle'
  // 调用与结果在库里是两条记录：结果并进调用卡片，单独的结果条目不再重复渲染
  const { outputs, merged } = pairToolResults(messages)
  // 工具调用默认不展示；只有等待确认的调用保留卡片（否则无法批准）
  const pending = pendingCallIds ?? new Set<string>()
  const visible = messages.filter((message) => {
    if (!isRenderable(message) || merged.has(message.id)) return false
    if (message.role === 'tool') return false
    if (message.item_type === 'function_call') return pending.has(callIdOf(message))
    return true
  })
  // 流式中的 pending tool 同时存在于消息与 stream.tools；不要渲染两张审批卡
  const visiblePendingCallIds = new Set(
    visible
      .filter((message) => message.item_type === 'function_call')
      .map((message) => callIdOf(message)),
  )
  const streamPendingIds = new Set(
    stream.tools.filter((tool) => pending.has(tool.call_id)).map((tool) => tool.call_id),
  )
  // 会话在“审批挂起”后结束/刷新时，function_call 消息可能不存在；
  // 用服务端 pending 记录补卡片，否则用户只看到对话停住。
  const orphanApprovals = (pendingApprovals ?? []).filter(
    (approval) =>
      pending.has(approval.call_id) &&
      !visiblePendingCallIds.has(approval.call_id) &&
      !streamPendingIds.has(approval.call_id),
  )

  return (
    <div className="@container relative flex min-h-0 min-w-0 flex-1 flex-col">
      <div
        ref={scrollRef}
        data-chat-scroll
        onScroll={handleScroll}
        className="mx-auto flex w-full min-w-0 max-w-3xl flex-1 flex-col gap-5 overflow-y-auto px-3 py-4 md:px-5 md:py-6"
      >
        {empty ? (
          <div className="mx-auto mt-16 max-w-md text-center">
            <p className="text-15 font-medium text-ink">开始一段对话</p>
          </div>
        ) : null}

        {visible.map((message, index) => {
          // 按轮分组：turn_id 变了就插一条「第 N 轮 · 时间」分隔
          const previousTurn = index > 0 ? visible[index - 1].turn_id : null
          const showTurnLabel = Boolean(message.turn_id) && message.turn_id !== previousTurn
          const entry = message.turn_id ? turnById.get(message.turn_id) : undefined
          return (
            <div
              key={message.id}
              className="flex flex-col gap-2"
              // 每轮的首条消息是跳转锚点（轮次导航按它量位置）
              data-turn-id={showTurnLabel ? message.turn_id : undefined}
            >
              {showTurnLabel ? (
                <div className="flex items-center gap-2 text-[11px] text-ink-3">
                  <span className="h-px flex-1 bg-line" />
                  <span className="tnum">
                    第 {entry?.index ?? turnNumber(visible, message.turn_id)} 轮 ·{' '}
                    {formatTime(message.created_at)}
                  </span>
                  <span className="h-px flex-1 bg-line" />
                </div>
              ) : null}
              <MessageBubble
                message={message}
                onRetry={onRetry}
                outputItem={
                  message.item_type === 'function_call' ? outputs.get(callIdOf(message)) : undefined
                }
                pendingCallIds={pendingCallIds}
                onDecideTool={onDecideTool}
                decidingTool={decidingTool}
              />
            </div>
          )
        })}

        {orphanApprovals.map((approval) => (
          <ToolCallCard
            key={approval.call_id}
            tool={{
              call_id: approval.call_id,
              name: approval.name,
              arguments: JSON.stringify(approval.arguments),
              requires_approval: true,
              awaitingApproval: true,
              status: '待确认',
              reason: '等待人工确认',
            }}
            onDecide={onDecideTool}
            deciding={decidingTool}
          />
        ))}

        {pendingUser ? (
          <div className="flex justify-end">
            <div className="max-w-[85%] whitespace-pre-wrap rounded-[14px] rounded-br-[4px] bg-accent px-3.5 py-2 text-14 leading-relaxed text-white">
              {pendingUser}
            </div>
          </div>
        ) : null}

        {stream.status !== 'idle' ? (
          <div
            className="flex flex-col gap-1"
            aria-live="polite"
            aria-busy={stream.status === 'streaming'}
          >
            {stream.reasoning ? <ReasoningBlock content={stream.reasoning} /> : null}

            {stream.tools
              .filter((tool) => pending.has(tool.call_id) && !visiblePendingCallIds.has(tool.call_id))
              .map((tool) => (
                <ToolCallCard
                  key={tool.call_id}
                  tool={tool}
                  onDecide={onDecideTool}
                  deciding={decidingTool}
                />
              ))}

            {stream.text ? (
              <div className="w-full text-14 leading-relaxed text-ink">
                <Markdown>{stream.text}</Markdown>
              </div>
            ) : null}

            {stream.status === 'streaming' ? (
              <div
                className="flex items-center gap-2 text-13 text-ink-3"
                aria-live="polite"
                aria-busy="true"
              >
                <span className="h-3 w-3 shrink-0 animate-spin rounded-full border-2 border-line-strong border-t-accent" />
                <span>{activity}</span>
                <span className="tnum text-[11px] text-ink-3">{formatElapsed(elapsed)}</span>
              </div>
            ) : null}

            {stream.citations.length > 0 ? (
              <ul className="flex flex-wrap gap-2">
                {stream.citations.map((citation, index) => (
                  <li
                    key={`${citation.doc_id}-${index}`}
                    className="rounded-[7px] bg-surface-2 px-2 py-1 text-[11px] text-ink-2"
                  >
                    {citation.heading ? `${citation.title} · ${citation.heading}` : citation.title}
                  </li>
                ))}
              </ul>
            ) : null}

            {stream.error ? (
              <ErrorBar
                code={stream.error.code}
                message={stream.error.message}
                retryable={stream.error.retryable}
                onRetry={onRetry}
              />
            ) : null}

            {stream.stopped ? <p className="text-13 text-ink-3">已停止</p> : null}

            <UsageBadge usage={stream.usage} />
          </div>
        ) : null}
      </div>

      {rail}

      {/* 跳转/上滑离开底部后给一条回到最新的退路，避免"找不到怎么回去" */}
      {awayFromBottom ? (
        <button
          type="button"
          onClick={backToLatest}
          aria-label="回到最新"
          title="回到最新"
          className="absolute bottom-3 left-1/2 z-10 flex h-11 -translate-x-1/2 items-center gap-1.5 rounded-full border border-line bg-surface px-4 text-13 text-ink-2 shadow-[var(--shadow-pop)] hover:text-ink"
        >
          <svg viewBox="0 0 24 24" className="h-4 w-4" fill="none" aria-hidden="true">
            <path
              d="M12 5v14m0 0 6-6m-6 6-6-6"
              stroke="currentColor"
              strokeWidth="1.6"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
          回到最新
        </button>
      ) : null}
    </div>
  )
}

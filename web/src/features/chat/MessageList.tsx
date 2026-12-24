import { useEffect, useMemo, useRef, useState } from 'react'

import type {
  ApprovalDecision,
  HumanInput,
  Message,
  ToolApproval,
  TurnFilesItem,
} from '../../api/types'
import { formatTime } from '../../lib/format'
import { Markdown } from '../../components/Markdown'
import { EmptyState } from './EmptyState'
import { ErrorBar } from './ErrorBar'
import { MessageBubble } from './MessageBubble'
import { isRenderable } from './messageFailure'
import { ReasoningBlock } from './ReasoningBlock'
import { ToolCallCard, type PendingQuestion } from './ToolCallCard'
import { TurnDeliverables } from './TurnDeliverables'
import { TurnToolSummary } from './TurnToolSummary'
import {
  DEFAULT_DELIVERABLE_EXTENSIONS,
  type TurnFile,
  collectTurnFiles,
  filterByExtensions,
  fromServerTurnFiles,
  mergeTurnFiles,
} from './turnFiles'
import { callIdOf, pairToolResults } from './toolItems'
import { collectToolRuns, type ToolRun } from './toolRuns'
import { UsageBadge } from './UsageBadge'
import type { StreamState } from './streamReducer'
import { useApprovalReveal } from './useApprovalReveal'
import { useTurnNav, type TurnJumpRequest } from './useTurnNav'
import type { ReadingAnchor } from './turnScroll'
import type { TurnEntry } from './turnIndex'

interface MessageListProps {
  sessionId: string | null
  messages: Message[]
  /** 刚发出去、还没落库的用户消息。 */
  pendingUser: string | null
  /** 正在生成的那条助手消息。 */
  stream: StreamState
  onRetry?: (turnId?: string) => void
  /** 对挂起的工具调用做决定。 */
  onDecideTool?: (callId: string, decision: ApprovalDecision) => void
  /** 正在提交决定。 */
  decidingTool?: boolean
  /** 还在等确认的 call_id（刷新后历史里的卡片也要能批准）。 */
  pendingCallIds?: Set<string>
  /** 服务端 pending 审批记录：即使消息里没有对应 function_call，也要显示卡片。 */
  pendingApprovals?: ToolApproval[]
  /** 服务端 pending 提问记录：等答案的卡片（与审批分开）。 */
  pendingQuestions?: HumanInput[]
  /** 回答一条提问：input_id 用来打回答端点，call_id 用来恢复那一轮。 */
  onAnswerQuestion?: (inputId: string, callId: string, answer: string) => void
  /** 轮次索引（由 buildTurnIndex 生成，顶栏与分隔线共用同一份）。 */
  turns?: TurnEntry[]
  /** 当前正在读的轮。 */
  activeTurnId?: string | null
  onActiveTurnChange?: (turnId: string | null) => void
  /** 跳转请求（`nonce` 变化才执行）。 */
  jumpRequest?: TurnJumpRequest | null
  onJumped?: (turnId: string) => void
  /** 阅读位置变化（节流后回调，用于刷新后回到原处）。 */
  onReadingAnchor?: (anchor: ReadingAnchor) => void
  /** 是否贴着底部（上层据此显示「回到最新」）。 */
  onFollowChange?: (stick: boolean) => void
  /** 该会话上次读到的位置。 */
  restoreAnchor?: ReadingAnchor | null
  /** 还有更早的消息没取回（服务端 next_cursor 非空）。 */
  hasEarlier?: boolean
  /** 正在取更早的一页。 */
  loadingEarlier?: boolean
  onLoadEarlier?: () => void
  /**
   * 服务端整会话的产出文件（`GET /sessions/{id}/turn-files`）。
   *
   * 只从已加载的消息页推产出的话，更早轮次根本没有卡片：长会话默认只加载最新
   * 80 条，前面的轮次看起来像什么都没产出。
   */
  serverTurnFiles?: TurnFilesItem[]
  /** 产出卡片收的后缀白名单；空 = 不按后缀过滤。 */
  deliverableExtensions?: string[]
  /** 空状态引导：把示例填进输入框。 */
  onPickSuggestion?: (text: string) => void
  onCreateProject?: () => void
  onOpenSettings?: () => void
  /** 当前是否至少有一个可用模型。 */
  modelReady?: boolean
  /** 最后一轮的 id：只有它允许重新生成 / 编辑重发。 */
  lastTurnId?: string | null
  /** 正在生成：隐藏改写动作。 */
  streaming?: boolean
  onRegenerate?: (turnId: string) => void
  onEdit?: (turnId: string, text: string) => void
  /** 手机端：待处理按钮由底部抽屉接管。 */
  mobile?: boolean
}

const TOOL_ACTIVITY: Record<string, string> = {
  bash: '执行 bash',
  read: '读取文件',
  glob: '查找文件',
  grep: '搜索代码',
  write: '写入文件',
  edit: '修改文件',
  git_commit: '提交代码',
  git_push: '推送代码',
  git_sync: '同步代码',
  self_check: '质量门',
  web_search: '联网搜索',
  web_fetch: '抓取网页',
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
  pendingQuestions,
  onAnswerQuestion,
  turns,
  activeTurnId,
  onActiveTurnChange,
  jumpRequest,
  onJumped,
  onReadingAnchor,
  onFollowChange,
  restoreAnchor,
  hasEarlier = false,
  loadingEarlier = false,
  onLoadEarlier,
  serverTurnFiles,
  deliverableExtensions,
  onPickSuggestion,
  onCreateProject,
  onOpenSettings,
  modelReady = true,
  lastTurnId = null,
  streaming = false,
  onRegenerate,
  onEdit,
  mobile = false,
}: MessageListProps) {
  const startedAtRef = useRef<number | null>(null)
  const [elapsed, setElapsed] = useState(0)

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

  // 跟随、跳转、阅读位置都在这个 hook 里；列表只负责渲染
  const turnList = turns ?? []
  const { scrollRef, handleScroll, turnById } = useTurnNav({
    sessionId,
    messages,
    pendingUser,
    stream,
    turns: turnList,
    activeTurnId,
    onActiveTurnChange,
    jumpRequest,
    onJumped,
    onReadingAnchor,
    onFollowChange,
    restoreAnchor,
  })

  // 「加载更早」：插入更早的消息后把滚动位置下移同样的高度，视线不跳。
  const earlierRestoreRef = useRef<{ height: number } | null>(null)
  useEffect(() => {
    const pending = earlierRestoreRef.current
    const scroller = scrollRef.current
    if (!pending || !scroller) return
    earlierRestoreRef.current = null
    scroller.scrollTop += scroller.scrollHeight - pending.height
  }, [messages, scrollRef])

  const empty = messages.length === 0 && !pendingUser && stream.status === 'idle'
  // 调用与结果在库里是两条记录：结果并进调用卡片，单独的结果条目不再重复渲染
  const { outputs, merged } = pairToolResults(messages)
  const toolRunsByTurn = useMemo(() => collectToolRuns(messages), [messages])
  // 工具调用默认不展示；只有等待确认的调用保留卡片（否则无法批准）。
  // 产出文件改由本轮最后一轮消息后的 TurnDeliverables 统一展示。
  const pending = pendingCallIds ?? new Set<string>()
  const visible = messages.filter((message) => {
    if (!isRenderable(message) || merged.has(message.id)) return false
    if (message.role === 'tool') return false
    if (message.item_type === 'function_call') return pending.has(callIdOf(message))
    return true
  })
  // 每轮最后一条可见消息之后挂「本轮产出」卡片，路径来自成功的写工具结果
  // 与 bash 命令的工作区变更快照（脚本生成的产物不经 write/edit）。
  //
  // 数据以服务端整会话聚合为准（不受消息分页影响），本地这一页只用来补 diff
  // 正文与更细的行数；服务端还没刷新到的那一轮直接用本地的。
  const localTurnFiles = useMemo(() => collectTurnFiles(messages), [messages])
  const serverByTurn = useMemo(
    () => fromServerTurnFiles(serverTurnFiles ?? []),
    [serverTurnFiles],
  )
  const turnFiles = useMemo(() => {
    const merged = mergeTurnFiles(localTurnFiles, serverByTurn)
    // 服务端白名单还没到（首次渲染、设置查询未回）就先按默认收，避免闪一下
    // 被默认排除的文件再消失。
    const allowed = deliverableExtensions ?? DEFAULT_DELIVERABLE_EXTENSIONS
    const filtered = new Map<string, TurnFile[]>()
    for (const [turnId, files] of merged) {
      const kept = filterByExtensions(files, allowed)
      if (kept.length > 0) filtered.set(turnId, kept)
    }
    return filtered
  }, [localTurnFiles, serverByTurn, deliverableExtensions])
  const lastVisibleByTurn = new Map<string, string>()
  for (const message of visible) {
    if (message.turn_id) lastVisibleByTurn.set(message.turn_id, message.id)
  }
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
  // 待回答的提问按 call_id 归位：卡在消息里的调用要能就地渲染问题。
  const questionByCallId = new Map<string, PendingQuestion>()
  for (const item of pendingQuestions ?? []) {
    questionByCallId.set(item.call_id, {
      input_id: item.input_id,
      call_id: item.call_id,
      question: item.question,
      options: item.options ?? [],
    })
  }
  const orphanApprovals = (pendingApprovals ?? []).filter(
    (approval) =>
      pending.has(approval.call_id) &&
      !visiblePendingCallIds.has(approval.call_id) &&
      !streamPendingIds.has(approval.call_id),
  )

  // 手机键盘弹起 / 小屏时挂起的审批可能整块落在折叠线以下：出现即滚进可视区
  const pendingCardCount = pending.size
  useApprovalReveal(scrollRef, pendingCardCount)

  return (
    <div
      ref={scrollRef}
      data-chat-scroll
      onScroll={handleScroll}
      className="ade-chat-scroll mx-auto flex w-full min-w-0 max-w-3xl flex-1 flex-col gap-5 overflow-y-auto px-3 py-4 md:px-5 md:py-6"
    >
      {hasEarlier || loadingEarlier ? (
        <div className="flex shrink-0 justify-center">
          <button
            type="button"
            disabled={loadingEarlier}
            onClick={() => {
              if (!scrollRef.current || loadingEarlier) return
              earlierRestoreRef.current = { height: scrollRef.current.scrollHeight }
              onLoadEarlier?.()
            }}
            className="h-7 rounded-[7px] border border-line-strong px-3 text-12 text-ink-2 hover:bg-surface-2 disabled:opacity-50"
          >
            {loadingEarlier ? '加载中…' : '加载更早的消息'}
          </button>
        </div>
      ) : null}
      {empty ? (
        <EmptyState
          onPickSuggestion={onPickSuggestion ?? (() => {})}
          onCreateProject={onCreateProject ?? (() => {})}
          onOpenSettings={onOpenSettings ?? (() => {})}
          modelReady={modelReady}
        />
      ) : null}

      {visible.map((message, index) => {
        // 按轮分组：turn_id 变了就插一条「第 N 轮 · 时间」分隔
        const previousTurn = index > 0 ? visible[index - 1].turn_id : null
        const showTurnLabel = Boolean(message.turn_id) && message.turn_id !== previousTurn
        return (
          <div
            key={message.id}
            className="flex flex-col gap-2"
            // 每轮的首条消息就是跳转锚点（轮次导航按它量位置）
            data-turn-id={showTurnLabel ? message.turn_id : undefined}
          >
            {showTurnLabel ? (
              <div className="flex items-center gap-2 text-12 text-ink-3">
                <span className="h-px flex-1 bg-line" />
                <span className="tnum">
                  第 {turnById.get(message.turn_id ?? '')?.index ?? turnNumber(visible, message.turn_id)} 轮 ·{' '}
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
              sessionId={sessionId}
              onDecideTool={onDecideTool}
              onAnswerQuestion={onAnswerQuestion}
              pendingQuestion={questionByCallId.get(callIdOf(message)) ?? null}
              decidingTool={decidingTool}
              isLastTurn={Boolean(lastTurnId && message.turn_id === lastTurnId)}
              streaming={streaming}
              onRegenerate={onRegenerate}
              onEdit={onEdit}
              hidePendingActions={mobile}
            />
            {message.turn_id && lastVisibleByTurn.get(message.turn_id) === message.id ? (
              (turnFiles.get(message.turn_id)?.length ?? 0) > 0 ||
              (toolRunsByTurn.get(message.turn_id)?.length ?? 0) > 0 ? (
                <div className="flex flex-col gap-1.5">
                  {(turnFiles.get(message.turn_id)?.length ?? 0) > 0 ? (
                    <TurnDeliverables
                      sessionId={sessionId}
                      files={turnFiles.get(message.turn_id) ?? []}
                    />
                  ) : null}
                  <TurnToolSummary
                    runs={(toolRunsByTurn.get(message.turn_id) ?? []).filter(
                      (run) => !pending.has(run.callId),
                    )}
                    sessionId={sessionId}
                  />
                </div>
              ) : null
            ) : null}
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
          sessionId={sessionId}
          onDecide={onDecideTool}
          onAnswer={onAnswerQuestion}
          pendingQuestion={questionByCallId.get(approval.call_id) ?? null}
          deciding={decidingTool}
          hideActions={mobile}
        />
      ))}

      {/* 消息里没有对应 function_call 时，提问也要有卡片可答。 */}
      {(pendingQuestions ?? [])
        .filter(
          (item) =>
            !visiblePendingCallIds.has(item.call_id) && !streamPendingIds.has(item.call_id),
        )
        .map((item) => (
          <ToolCallCard
            key={item.input_id}
            tool={{
              call_id: item.call_id,
              name: item.name,
              arguments: '{}',
              requires_approval: false,
              awaitingAnswer: true,
              status: '等你回答',
            }}
            sessionId={sessionId}
            onAnswer={onAnswerQuestion}
            pendingQuestion={{
              input_id: item.input_id,
              call_id: item.call_id,
              question: item.question,
              options: item.options ?? [],
            }}
            deciding={decidingTool}
            hideActions={mobile}
          />
        ))}

      {pendingUser ? (
        <div className="flex justify-end">
          <div className="ade-wrap-text max-w-[85%] rounded-[14px] rounded-br-[4px] bg-accent px-3.5 py-2 text-14 leading-relaxed text-white">
            {pendingUser}
          </div>
        </div>
      ) : null}

      {stream.status !== 'idle' ? (
        <div className="flex flex-col gap-1" aria-busy={stream.status === 'streaming'}>
          {stream.reasoning ? <ReasoningBlock content={stream.reasoning} /> : null}

          {stream.tools
            .filter((tool) => pending.has(tool.call_id) && !visiblePendingCallIds.has(tool.call_id))
            .map((tool) => (
              <ToolCallCard
                key={tool.call_id}
                tool={tool}
                sessionId={sessionId}
                onDecide={onDecideTool}
                onAnswer={onAnswerQuestion}
                pendingQuestion={questionByCallId.get(tool.call_id) ?? null}
                deciding={decidingTool}
                hideActions={mobile}
              />
            ))}

          {stream.text ? (
            <div className="w-full text-14 leading-relaxed text-ink">
              <Markdown>{stream.text}</Markdown>
            </div>
          ) : null}

          <TurnToolSummary
            runs={stream.tools
              .filter((tool) => !pending.has(tool.call_id))
              .map<ToolRun>((tool) => ({
                callId: tool.call_id,
                name: tool.name,
                arguments: tool.arguments,
                output:
                  tool.output === undefined
                    ? undefined
                    : typeof tool.output === 'string'
                      ? tool.output
                      : JSON.stringify(tool.output),
                status: tool.status,
                meta: tool.meta,
                error: tool.error,
              }))}
            live={stream.status === 'streaming'}
            sessionId={sessionId}
            onDecide={onDecideTool}
            deciding={decidingTool}
          />

          {stream.status === 'streaming' ? (
            <div className="flex items-center gap-2 text-13 text-ink-3" aria-live="polite" aria-busy="true">
              <span className="h-3 w-3 shrink-0 animate-spin rounded-full border-2 border-line-strong border-t-accent" />
              <span>{activity}</span>
              <span className="tnum text-12 text-ink-3">{formatElapsed(elapsed)}</span>
            </div>
          ) : null}

          {stream.citations.length > 0 ? (
            <ul className="flex flex-wrap gap-2">
              {stream.citations.map((citation, index) => (
                <li
                  key={`${citation.doc_id}-${index}`}
                  className="rounded-[7px] bg-surface-2 px-2 py-1 text-12 text-ink-2"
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
              onRetry={() => onRetry?.(stream.generationId ?? undefined)}
            />
          ) : null}

          {stream.stopped ? <p className="text-13 text-ink-3">已停止</p> : null}

          <UsageBadge usage={stream.usage} />
        </div>
      ) : null}
    </div>
  )
}

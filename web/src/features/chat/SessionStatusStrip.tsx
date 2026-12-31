import { useState } from 'react'
import { ChevronDown } from 'lucide-react'

import type { GoalResponse, InboxItem, SessionStatusResponse } from '../../api/types'
import { goalRoundsExhausted, goalStripLabel, showGoalPauseToggle } from './goalRound'
import { inboxSummary, inboxViews } from './inboxSemantics'
import type { SessionStatus } from './sessionStatus'

interface SessionStatusStripProps {
  status: SessionStatus
  server: SessionStatusResponse | undefined
  goal: GoalResponse | undefined
  inbox: InboxItem[]
  isStreaming: boolean
  healthHint: string
  onStop: () => void
  onToggleGoal: () => void
  onContinueGoal: () => void
  onResolvePending: () => void
  onSteerInbox: (item: InboxItem) => void
  onRemoveInbox: (item: InboxItem) => void
}

/**
 * 会话状态的一条主行。
 *
 * 以前「等确认 / 在生成 / 服务端仍在跑 / Goal / 收件箱 / 网关健康」是 6 条
 * 独立横条，叠起来能把正文顶下去一大截。这里只保留一行摘要，细节收进展开区；
 * 真正的“去处理”按钮留在行尾，手机上也能直接够到。
 */
export function SessionStatusStrip({
  status,
  server,
  goal,
  inbox,
  isStreaming,
  healthHint,
  onStop,
  onToggleGoal,
  onContinueGoal,
  onResolvePending,
  onSteerInbox,
  onRemoveInbox,
}: SessionStatusStripProps) {
  const [open, setOpen] = useState(false)
  const pending = status.pendingInteraction
  const progress = server?.progress
  const remoteRunning = Boolean(server?.running) && !isStreaming
  const goalActive = goal?.goal?.phase === 'active'
  // 目标被暂停（按停止取消当前轮 → cancel → pause，或人工暂停）后，
  // 状态条仍要出现：它是「继续目标 / 恢复续行」唯一的入口，藏起来就再也点不到。
  const goalPaused = goal?.goal?.phase === 'paused'
  const queued = inbox.length
  const hasAny =
    pending || server?.running || goalActive || goalPaused || queued > 0 || Boolean(healthHint)

  if (!hasAny) return null

  const tone = pending || healthHint ? 'warn' : 'muted'
  const label = pending
    ? status.pendingQuestion
      ? '等你回答一个问题'
      : '有工具调用等待你确认'
    : healthHint
      ? healthHint
      : server?.running
        ? progress?.round
          ? `第 ${progress.round} 回合 · 工具 ${progress.tool_calls ?? 0} 次 · 已改 ${progress.written_files ?? 0} 个文件${
              progress.compactions ? ` · 压缩 ${progress.compactions} 次` : ''
            }`
          : isStreaming
            ? '正在生成'
            : '服务端仍在生成这一轮'
        : goalActive || goalPaused
          ? goalStripLabel(goal?.goal)
          : ''
  const detailsAvailable =
    Boolean(goal?.goal) ||
    queued > 0 ||
    Boolean(progress) ||
    Boolean(server?.detached) ||
    Boolean(healthHint)

  return (
    <div
      className={`shrink-0 border-b border-line text-12 ${
        tone === 'warn' ? 'bg-warn-soft/60 text-warn' : 'bg-surface-2 text-ink-3'
      }`}
    >
      <div className="flex min-h-8 items-center gap-2 px-3 py-1">
        <span
          className={`h-1.5 w-1.5 shrink-0 rounded-full ${
            pending ? 'bg-warn' : server?.running ? 'bg-accent' : 'bg-ink-3/50'
          }`}
          aria-hidden="true"
        />
        <button
          type="button"
          onClick={() => detailsAvailable && setOpen((value) => !value)}
          aria-expanded={detailsAvailable ? open : undefined}
          className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
        >
          <span className="min-w-0 truncate">{label}</span>
          {queued > 0 ? (
            <span className="shrink-0 rounded bg-surface px-1.5 text-11 text-ink-2">
              排队 {queued}
            </span>
          ) : null}
          {detailsAvailable ? (
            <ChevronDown
              className={`h-3.5 w-3.5 shrink-0 transition-transform ${open ? 'rotate-180' : ''}`}
              aria-hidden="true"
            />
          ) : null}
        </button>
        {pending ? (
          <button
            type="button"
            onClick={onResolvePending}
            className="shrink-0 rounded-[6px] border border-warn/40 bg-surface px-2 py-1 text-12 font-medium text-warn hover:bg-warn-soft"
          >
            去处理
          </button>
        ) : remoteRunning ? (
          <button
            type="button"
            onClick={onStop}
            className="shrink-0 rounded-[6px] border border-line-strong bg-surface px-2 py-1 text-12 text-ink-2 hover:bg-surface-2"
          >
            停止
          </button>
        ) : null}
      </div>

      {open ? (
        <div className="border-t border-line/70 px-3 py-2 text-ink-2">
          {goal?.goal ? (
            <div className="mb-2 flex flex-wrap items-center gap-2">
              <span className="min-w-0 flex-1 truncate text-12 text-ink-3">
                Goal：{goal.goal.objective}
              </span>
              {showGoalPauseToggle(goal.goal.phase, goal.armed) ? (
                <button
                  type="button"
                  onClick={onToggleGoal}
                  className="shrink-0 rounded border border-line-strong bg-surface px-2 py-0.5 text-12 text-ink-2 hover:bg-surface-2"
                >
                  暂停续行
                </button>
              ) : null}
              <button
                type="button"
                onClick={onContinueGoal}
                disabled={
                  isStreaming ||
                  goalRoundsExhausted(goal.goal.rounds_started, goal.goal.max_rounds)
                }
                className="shrink-0 rounded border border-line-strong bg-surface px-2 py-0.5 text-12 text-ink-2 hover:bg-surface-2 disabled:opacity-40"
              >
                继续目标
              </button>
            </div>
          ) : null}

          {queued > 0 ? (
            <div className="mb-2">
              <p className="mb-1 text-12 text-ink-3">
                {inboxSummary(inbox, Boolean(server?.running))}
              </p>
              <ul className="space-y-1">
                {inboxViews(inbox, Boolean(server?.running)).map(({ item, label: targetLabel, degraded }) => (
                  <li key={item.id} className="flex items-center gap-2">
                    <span
                      className={`shrink-0 text-11 ${degraded ? 'text-warn' : 'text-ink-3'}`}
                      title={degraded ? '提交时是插话，但那一轮已经结束，改为等下一轮' : targetLabel}
                    >
                      {targetLabel}
                    </span>
                    <span className="min-w-0 flex-1 truncate text-12" title={item.text}>
                      {item.text}
                    </span>
                    {item.state === 'claimed' ? (
                      <span className="shrink-0 text-11 text-ink-3">派发中</span>
                    ) : (
                      <>
                        {item.target === 'next_turn' ? (
                          <button
                            type="button"
                            onClick={() => onSteerInbox(item)}
                            className="shrink-0 rounded border border-line px-1.5 py-0.5 text-11 text-ink-3 hover:bg-surface"
                          >
                            改为插话
                          </button>
                        ) : null}
                        <button
                          type="button"
                          onClick={() => onRemoveInbox(item)}
                          className="shrink-0 rounded border border-line px-1.5 py-0.5 text-11 text-ink-3 hover:bg-surface"
                        >
                          移除
                        </button>
                      </>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}

          {progress ? (
            <p className="mb-1 text-12 text-ink-3">
              本回合工具 {progress.tool_calls ?? 0} 次 · 写入 {progress.written_files ?? 0} 个文件
              {progress.created_files ? ` · 新建 ${progress.created_files} 个` : ''}
              {progress.compactions ? ` · 压缩 ${progress.compactions} 次` : ''}
              {progress.input_tokens
                ? ` · 输入 ${(progress.input_tokens / 1000).toFixed(1)}k token`
                : ''}
              {progress.elapsed_ms
                ? ` · 已用时 ${Math.floor(progress.elapsed_ms / 1000)}s`
                : ''}
            </p>
          ) : null}
          {server?.detached ? (
            <p className="mb-1 text-12 text-ink-3">
              页面离线期间生成没有中断；回前台会自动同步这一轮。
            </p>
          ) : null}
          {healthHint ? <p className="text-12 text-warn">{healthHint}</p> : null}
        </div>
      ) : null}
    </div>
  )
}

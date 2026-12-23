import { useEffect, useRef, useState } from 'react'
import { Bell, ChevronRight } from 'lucide-react'

import type { PendingResponse } from '../../api/types'

interface PendingCenterProps {
  pending: PendingResponse | undefined
  /** 跳到某条待办所在的会话。 */
  onOpenSession: (sessionId: string) => void
}

interface Row {
  key: string
  sessionId: string
  sessionTitle: string
  kind: 'approval' | 'question'
  title: string
  detail: string
  createdAt: string
}

function summarizeArgs(args: Record<string, unknown>): string {
  for (const key of ['command', 'path', 'pattern', 'question']) {
    const value = args[key]
    if (typeof value === 'string' && value.trim()) {
      return value.length > 72 ? `${value.slice(0, 72)}…` : value
    }
  }
  return ''
}

function rowsOf(pending: PendingResponse | undefined): Row[] {
  if (!pending) return []
  const approvals: Row[] = pending.approvals.map((item) => ({
    key: `approval-${item.session_id}-${item.call_id}`,
    sessionId: item.session_id,
    sessionTitle: item.session_title || '未命名会话',
    kind: 'approval' as const,
    title: `${item.name || '工具'} 等待确认`,
    detail: summarizeArgs(item.arguments),
    createdAt: item.created_at,
  }))
  const questions: Row[] = pending.questions.map((item) => ({
    key: `question-${item.input_id}`,
    sessionId: item.session_id,
    sessionTitle: item.session_title || '未命名会话',
    kind: 'question' as const,
    title: '等你回答',
    detail: item.question.length > 72 ? `${item.question.slice(0, 72)}…` : item.question,
    createdAt: item.created_at,
  }))
  return [...approvals, ...questions].sort((a, b) => (a.createdAt < b.createdAt ? 1 : -1))
}

/**
 * 顶栏待办中心：跨会话的审批与提问。
 *
 * Agent 停下来等你点是整条链路里最容易被忽略的状态——以前只有一条会在手机上
 * 被 `hidden sm:flex` 隐藏的横条。这里给一个常驻入口 + 数字角标，点开能直接跳到
 * 对应会话；标题栏同时由 ChatPage 写成 `(N) 待确认 · …`。
 */
export function PendingCenter({ pending, onOpenSession }: PendingCenterProps) {
  const [open, setOpen] = useState(false)
  const [notifyPermission, setNotifyPermission] = useState<NotificationPermission | 'unsupported'>(
    () =>
      typeof window !== 'undefined' && 'Notification' in window
        ? Notification.permission
        : 'unsupported',
  )
  const rootRef = useRef<HTMLDivElement | null>(null)
  const rows = rowsOf(pending)
  const count = rows.length

  useEffect(() => {
    if (!open) return
    const onPointerDown = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false)
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('mousedown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [open])

  // 没有待办时不占顶栏位置；有则常驻，数量和标题一起提示。
  if (count === 0) return null

  return (
    <div className="relative shrink-0" ref={rootRef}>
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={`待处理 ${count} 项`}
        title={`${count} 项等待你处理`}
        className="relative flex h-11 w-11 items-center justify-center rounded-[8px] text-warn hover:bg-warn-soft focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent md:h-9 md:w-9"
      >
        <Bell className="h-[19px] w-[19px]" strokeWidth={1.7} aria-hidden="true" />
        <span className="tnum absolute right-1 top-1 flex h-4 min-w-4 items-center justify-center rounded-full bg-warn px-1 text-11 font-semibold leading-none text-white">
          {count > 9 ? '9+' : count}
        </span>
      </button>

      {open ? (
        <div
          role="dialog"
          aria-label="待处理事项"
          className="fixed right-2 top-[5.5rem] z-50 w-[min(370px,calc(100vw-1rem))] overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface shadow-pop md:absolute md:right-0 md:top-[calc(100%+6px)] md:w-[370px]"
        >
          <div className="flex items-center gap-2 border-b border-line px-3 py-2">
            <span className="text-13 font-medium text-ink">等待你处理</span>
            <span className="tnum text-12 text-ink-3">{count} 项</span>
          </div>
          <ul className="max-h-[min(60vh,420px)] overflow-y-auto overscroll-contain">
            {rows.map((row) => (
              <li key={row.key}>
                <button
                  type="button"
                  onClick={() => {
                    onOpenSession(row.sessionId)
                    setOpen(false)
                  }}
                  className="flex w-full items-start gap-2 border-b border-line px-3 py-2 text-left last:border-b-0 hover:bg-surface-2"
                >
                  <span
                    className={`mt-0.5 shrink-0 rounded px-1.5 py-0.5 text-11 ${
                      row.kind === 'approval'
                        ? 'bg-warn-soft text-warn'
                        : 'bg-accent-soft text-accent-strong'
                    }`}
                  >
                    {row.kind === 'approval' ? '审批' : '提问'}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-13 text-ink">{row.title}</span>
                    {row.detail ? (
                      <span className="mt-0.5 block truncate font-mono text-12 text-ink-3">
                        {row.detail}
                      </span>
                    ) : null}
                    <span className="mt-0.5 block truncate text-12 text-ink-3">
                      {row.sessionTitle}
                    </span>
                  </span>
                  <ChevronRight className="mt-1 h-3.5 w-3.5 shrink-0 text-ink-3" aria-hidden="true" />
                </button>
              </li>
            ))}
          </ul>
          {notifyPermission === 'default' ? (
            <div className="border-t border-line px-3 py-2">
              <button
                type="button"
                onClick={() => {
                  void Notification.requestPermission().then(setNotifyPermission)
                }}
                className="text-12 text-accent hover:underline"
              >
                页面在后台时也用桌面通知提醒我
              </button>
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}

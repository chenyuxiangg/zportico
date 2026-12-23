import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'

import { api } from '../../api/client'
import type { AutoResumeItem } from '../../api/types'
import { Button } from '../../components/Button'
import { useDocumentVisible } from '../../lib/useDocumentVisible'

const STATUS_LABEL: Record<AutoResumeItem['status'], string> = {
  'awaiting-decision': '待确认',
  queued: '已排队',
  resuming: '恢复中',
  resumed: '已继续',
  failed: '恢复失败',
  dismissed: '已忽略',
}

/** 服务重启后的恢复卡：列出被中断的会话，继续或忽略。 */
export function AutoResumeCard() {
  const visible = useDocumentVisible()
  const query = useQuery({
    queryKey: ['auto-resume'],
    queryFn: api.getAutoResume,
    refetchInterval: visible ? 4_000 : false,
    retry: false,
  })
  const [selected, setSelected] = useState<string[]>([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const data = query.data
  const runId = data?.previous_run?.id ?? null

  useEffect(() => {
    if (!data) return
    setSelected(
      data.items
        .filter((item) => item.status === 'awaiting-decision')
        .map((item) => item.session_id),
    )
    // 只在这一次重启的恢复项首次出现时初始化；轮询刷新不要清掉用户勾选。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runId])

  if (!data || data.items.length === 0) return null
  const awaiting = data.items.filter((item) => item.status === 'awaiting-decision')
  const choose = (sessionId: string) =>
    setSelected((prev) =>
      prev.includes(sessionId)
        ? prev.filter((id) => id !== sessionId)
        : [...prev, sessionId],
    )

  const decide = async (
    resume: string[],
    dismiss: string[],
    options: { resumeAll?: boolean; dismissAll?: boolean } = {},
  ) => {
    setBusy(true)
    setError(null)
    try {
      await api.decideAutoResume(resume, dismiss, options)
      await query.refetch()
    } catch (err) {
      setError(err instanceof Error ? err.message : '恢复操作失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="fixed right-4 top-14 z-30 w-[min(380px,calc(100vw-2rem))] rounded-[var(--radius-card)] border border-line bg-surface p-3 shadow-pop">
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="text-13 font-medium text-ink">服务重启后有会话被中断</div>
          <div className="mt-0.5 text-12 text-ink-3">
            {data.previous_run?.started_at
              ? `本次启动 ${data.previous_run.started_at.replace('T', ' ').slice(0, 19)}`
              : '等待处理'}
            {data.total > data.items.length ? ` · 共 ${data.total} 个` : ''}
          </div>
        </div>
        <button
          type="button"
          aria-label="关闭恢复卡"
          onClick={() => void decide([], [], { dismissAll: true })}
          className="shrink-0 rounded px-1 text-16 leading-none text-ink-3 hover:bg-surface-2"
        >
          ×
        </button>
      </div>

      <div className="mt-2 max-h-[46vh] overflow-auto">
        {data.items.map((item) => {
          const canChoose = item.status === 'awaiting-decision'
          return (
            <label
              key={item.session_id}
              className="flex cursor-pointer items-start gap-2 rounded px-1 py-1.5 hover:bg-surface-2"
            >
              {canChoose ? (
                <input
                  type="checkbox"
                  checked={selected.includes(item.session_id)}
                  onChange={() => choose(item.session_id)}
                  className="mt-0.5"
                />
              ) : (
                <span className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              )}
              <span className="min-w-0 flex-1">
                <span className="block truncate text-12 text-ink">{item.title || item.session_id}</span>
                <span className="block text-12 text-ink-3">
                  {STATUS_LABEL[item.status] ?? item.status}
                  {item.error ? ` · ${item.error}` : ''}
                </span>
              </span>
            </label>
          )
        })}
      </div>

      {error ? <div className="mt-1 text-12 text-bad">{error}</div> : null}
      {data.total > data.items.length ? (
        <div className="mt-1 text-12 text-ink-3">
          还有 {data.total - data.items.length} 个未显示，可用「继续全部 / 全部不继续」。
        </div>
      ) : null}
      <div className="mt-2 flex items-center justify-end gap-2">
        <Button
          variant="ghost"
          size="sm"
          disabled={busy}
          onClick={() => void decide([], [], { dismissAll: true })}
        >
          全部不继续
        </Button>
        {data.total > data.items.length ? (
          <Button
            variant="ghost"
            size="sm"
            disabled={busy}
            onClick={() => void decide([], [], { resumeAll: true })}
          >
            继续全部
          </Button>
        ) : null}
        <Button
          variant="secondary"
          size="sm"
          disabled={busy || awaiting.length === 0}
          onClick={() => void decide(selected, [])}
        >
          继续选中（{selected.length}）
        </Button>
      </div>
    </div>
  )
}

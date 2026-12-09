import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'

import { api } from '../../api/client'
import type { SessionEvent } from '../../api/types'

interface EventStreamProps {
  sessionId: string | null
}

/** 事件类型的展示名。 */
const EVENT_LABELS: Record<string, string> = {
  'turn.context': '本轮上下文',
  start: '开始',
  'text.delta': '正文增量',
  'reasoning.delta': '推理增量',
  usage: '用量',
  end: '结束',
  error: '错误',
}

/** 从载荷里挑一句能说明这条事件内容的话。 */
function summarize(event: SessionEvent): string {
  const payload = (event.payload ?? {}) as Record<string, unknown>
  const text = payload.text
  if (typeof text === 'string' && text) return text
  if (event.type === 'usage') {
    const input = payload.input_tokens
    const output = payload.output_tokens
    if (typeof input === 'number' || typeof output === 'number') {
      return `输入 ${input ?? 0} · 输出 ${output ?? 0}`
    }
  }
  if (event.type === 'turn.context') {
    const alias = payload.alias
    const messageId = payload.message_id
    return [alias ? `别名 ${alias}` : null, messageId ? `消息 ${messageId}` : null]
      .filter(Boolean)
      .join(' · ')
  }
  if (event.type === 'end') {
    const reason = payload.finish_reason
    return typeof reason === 'string' ? reason : ''
  }
  if (event.type === 'start') {
    const provider = payload.provider
    const model = payload.model
    return [provider, model].filter(Boolean).join(' / ')
  }
  return ''
}

function eventTone(type: string): string {
  if (type === 'error') return 'text-red-600'
  if (type === 'reasoning.delta') return 'text-amber-600'
  if (type === 'usage') return 'text-slate-500'
  if (type === 'turn.context') return 'text-portico-600'
  return 'text-slate-700'
}

/** 压缩留痕：模型这一轮没看到的内容。 */
function CompactionTrace({ payload }: { payload: Record<string, unknown> }) {
  const compactions = (payload.compactions ?? []) as Record<string, unknown>[]
  if (!compactions.length) {
    return null
  }
  const trace = compactions[compactions.length - 1]
  const before = Number(trace.estimated_tokens_before ?? 0)
  const after = Number(trace.estimated_tokens_after ?? 0)
  const dropped = (trace.dropped ?? []) as Record<string, unknown>[]
  const truncated = dropped.filter((d) => d.action === 'truncate').length
  const window = Number(trace.context_window ?? 0)
  const trigger = trace.trigger === 'context-overflow' ? '溢出后重压' : '上下文压力'
  return (
    <div className="mt-2 rounded-lg bg-amber-50 px-3 py-2 text-xs text-amber-800">
      <div className="mb-1 font-medium">
        这一轮裁掉了 {dropped.length} 条旧消息
        {truncated ? `（其中 ${truncated} 条正文被截断）` : ''}
        <span className="ml-1 font-normal text-amber-700">（{trigger}）</span>
      </div>
      <div>
        估算 {before.toLocaleString()} → {after.toLocaleString()} token
        {window ? `（窗口 ${window.toLocaleString()}）` : ''}
      </div>
    </div>
  )
}

/** 请求侧摘要：模型这一轮实际收到的东西。 */
function RequestSummary({ payload }: { payload: Record<string, unknown> }) {
  const request = (payload.request ?? null) as Record<string, unknown> | null
  if (!request) {
    return <p className="text-xs text-slate-400">这一轮没有记录到请求摘要。</p>
  }
  const blocks = (request.system_blocks ?? []) as Record<string, unknown>[]
  const tools = (request.tools ?? []) as Record<string, unknown>[]
  const items = (request.items ?? []) as Record<string, unknown>[]
  const deployment = request.deployment as Record<string, unknown> | null
  const partCount = (item: Record<string, unknown>): number => {
    const parts = item.parts
    return Array.isArray(parts) ? parts.length : 0
  }

  return (
    <div className="mt-2 rounded-lg bg-slate-50 px-3 py-2 text-xs text-slate-600">
      <div className="mb-1 font-medium text-slate-700">模型这一轮收到什么</div>
      <dl className="grid grid-cols-[5rem_1fr] gap-x-2 gap-y-0.5">
        <dt className="text-slate-400">路由</dt>
        <dd>
          {deployment
            ? `${deployment.provider ?? ''} / ${deployment.model ?? ''}`
            : '未记录'}
        </dd>
        <dt className="text-slate-400">系统块</dt>
        <dd>{blocks.length ? blocks.map((b) => b.name).join('、') : '无'}</dd>
        <dt className="text-slate-400">工具</dt>
        <dd>{tools.length ? tools.map((t) => t.name).join('、') : '无'}</dd>
        <dt className="text-slate-400">消息</dt>
        <dd>
          {items.length
            ? items.map((i) => `${i.role ?? i.type}（${partCount(i)} 段）`).join('、')
            : '无'}
        </dd>
      </dl>
      <CompactionTrace payload={payload} />
    </div>
  )
}

/**
 * 会话事件流面板：按轮次分组列出这一轮发生过什么。
 *
 * 列表接口给的是瘦身载荷（长文本只留开头）；展开某轮时再按需取完整载荷，
 * 才能看到「模型这一轮实际收到了什么」。
 */
export function EventStream({ sessionId }: EventStreamProps) {
  const [expanded, setExpanded] = useState<string | null>(null)

  const eventsQuery = useQuery({
    queryKey: ['events', sessionId],
    queryFn: () => api.listEvents(sessionId ?? '', { limit: 200 }),
    enabled: Boolean(sessionId),
  })

  const turnQuery = useQuery({
    queryKey: ['turn', sessionId, expanded],
    queryFn: () => api.getTurn(sessionId ?? '', expanded ?? ''),
    enabled: Boolean(sessionId && expanded),
  })

  const turns = useMemo(() => {
    const grouped = new Map<string, SessionEvent[]>()
    for (const event of eventsQuery.data?.items ?? []) {
      const list = grouped.get(event.turn_id) ?? []
      list.push(event)
      grouped.set(event.turn_id, list)
    }
    return Array.from(grouped.entries()).map(([turnId, events]) => ({ turnId, events }))
  }, [eventsQuery.data])

  const fullEvents = turnQuery.data?.events
  const contextEvent = fullEvents?.find((event) => event.type === 'turn.context')

  if (!sessionId) {
    return (
      <div className="mx-auto mt-16 max-w-md text-center text-sm text-slate-400">
        <p className="mb-1 text-base font-medium text-slate-600">先选一个会话</p>
        <p>事件流记录每一轮模型看到了什么、产生了什么。</p>
      </div>
    )
  }

  return (
    <div className="mx-auto w-full max-w-3xl flex-1 overflow-y-auto px-5 py-6">
      {eventsQuery.isLoading ? (
        <p className="text-sm text-slate-400">正在读取事件流…</p>
      ) : null}

      {eventsQuery.isError ? (
        <p className="text-sm text-red-600">读取事件流失败：{eventsQuery.error.message}</p>
      ) : null}

      {!eventsQuery.isLoading && !eventsQuery.isError && turns.length === 0 ? (
        <p className="text-sm text-slate-400">这个会话还没有事件流。</p>
      ) : null}

      <div className="flex flex-col gap-4">
        {turns.map((turn, index) => {
          const open = expanded === turn.turnId
          const events = open && fullEvents ? fullEvents : turn.events
          return (
            <section key={turn.turnId} className="rounded-xl border border-slate-200 bg-white">
              <button
                type="button"
                className="flex w-full items-center gap-2 px-4 py-2.5 text-left"
                aria-expanded={open}
                onClick={() => setExpanded(open ? null : turn.turnId)}
              >
                <span className="rounded bg-slate-100 px-1.5 py-0.5 text-xs text-slate-500">
                  第 {turns.length - index} 轮
                </span>
                <span className="flex-1 truncate text-sm text-slate-600">
                  {summarize(turn.events[0]) || turn.turnId}
                </span>
                <span className="text-xs text-slate-400">{turn.events.length} 条</span>
                <span className="text-xs text-slate-400">{open ? '收起' : '展开'}</span>
              </button>

              {open ? (
                <>
                  <ul className="border-t border-slate-100 px-4 py-2">
                    {events.map((event) => (
                      <li key={event.id} className="flex items-baseline gap-2 py-1 text-xs">
                        <span className="w-8 shrink-0 text-right text-slate-300">
                          {event.seq}
                        </span>
                        <span className={`w-28 shrink-0 ${eventTone(event.type)}`}>
                          {EVENT_LABELS[event.type] ?? event.type}
                        </span>
                        <span className="min-w-0 flex-1 break-words text-slate-600">
                          {summarize(event)}
                        </span>
                      </li>
                    ))}
                  </ul>
                  {contextEvent ? <RequestSummary payload={contextEvent.payload} /> : null}
                </>
              ) : null}
            </section>
          )
        })}
      </div>
    </div>
  )
}

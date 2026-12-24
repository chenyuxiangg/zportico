import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'

import type { SessionEvent } from '../../api/types'
import { subscribeSession } from '../../api/sessionStream'
import { ChevronIcon } from '../../components/icons'
import { formatTokens } from '../../lib/format'
import {
  fetchTrajectoryEvents,
  TRAJECTORY_EVENT_TYPES,
  TRAJECTORY_MAX_EVENTS,
} from './trajectoryEvents'

interface TrajectoryViewProps {
  sessionId: string | null
}

interface StepRow {
  kind: 'step'
  round: number
  running: boolean
  durationMs: number | null
  ttftMs: number | null
  input: number
  output: number
  textChars: number
  tools: number
  finish: string | null
  payload: Record<string, unknown>
}

interface ToolRow {
  kind: 'tool'
  callId: string
  name: string
  arguments: Record<string, unknown>
  status: string
  durationMs: number | null
  exitCode: number | null
  path: string | null
  added: number | null
  removed: number | null
  round: number
  payload: Record<string, unknown>
}

type Row = StepRow | ToolRow

/** 一次压缩的留痕（来自 `turn.context.compactions`，含 HLCC 的 layers）。 */
interface CompactionView {
  trigger: string
  dropped: number
  kept: number
  before: number | null
  after: number | null
  window: number | null
  windowSource: string
  summarized: boolean
  summaryChars: number
  layers: Record<string, unknown> | null
}

interface TurnView {
  turnId: string
  index: number
  startedAt: string
  status: string
  durationMs: number | null
  rounds: number | null
  input: number
  output: number
  cost: number
  rows: Row[]
  compactions: CompactionView[]
  contextPayload?: Record<string, unknown>
}

function nested(payload: Record<string, unknown>, key: string): Record<string, unknown> {
  const value = payload[key]
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {}
}

function numberOr(value: unknown, fallback: number | null): number | null {
  return typeof value === 'number' ? value : fallback
}

function finiteOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

/** `turn.context.compactions` → 可渲染的压缩记录；字段缺失就按缺省值处理。 */
function readCompactions(payload: Record<string, unknown>): CompactionView[] {
  const raw = payload.compactions
  if (!Array.isArray(raw)) return []
  const rows: CompactionView[] = []
  for (const entry of raw) {
    if (!entry || typeof entry !== 'object') continue
    const item = entry as Record<string, unknown>
    rows.push({
      trigger: typeof item.trigger === 'string' ? item.trigger : 'pressure',
      dropped: finiteOrNull(item.dropped_count) ?? 0,
      kept: finiteOrNull(item.kept_items) ?? 0,
      before: finiteOrNull(item.estimated_tokens_before),
      after: finiteOrNull(item.estimated_tokens_after),
      window: finiteOrNull(item.context_window),
      windowSource:
        typeof item.context_window_source === 'string' ? item.context_window_source : '',
      summarized: Boolean(item.summarized),
      summaryChars: finiteOrNull(item.summary_chars) ?? 0,
      layers:
        item.layers && typeof item.layers === 'object'
          ? (item.layers as Record<string, unknown>)
          : null,
    })
  }
  return rows
}

/** 把事件流折成「turn → step → tool」的账本（M4-b）。 */
export function buildTurns(events: SessionEvent[]): TurnView[] {
  // 同一 call_id 可能因恢复/审批在多个 turn 重复出现；结果状态以全局为准，
  // 并且同一个工具调用只渲染一行，避免后到的 tool.call 把已完成状态重置成 pending。
  const resultStatus = new Map<string, string>()
  for (const event of events) {
    if (event.type !== 'tool.result') continue
    const callId = String(event.payload?.call_id ?? '')
    if (callId) resultStatus.set(callId, String(event.payload?.status ?? 'ok'))
  }
  const toolRows = new Map<string, ToolRow>()
  const buckets = new Map<string, SessionEvent[]>()
  for (const event of events) {
    const list = buckets.get(event.turn_id) ?? []
    list.push(event)
    buckets.set(event.turn_id, list)
  }
  const turns: TurnView[] = []
  let index = 0
  for (const [turnId, rawList] of buckets) {
    // 同一轮内按 seq 排：context(0) → 响应事件(1..N) → 请求留痕 → 轨迹账本(1e6+)
    const list = [...rawList].sort((a, b) => a.seq - b.seq)
    index += 1
    const turn: TurnView = {
      turnId,
      index,
      startedAt: list[0]?.created_at ?? '',
      status: 'completed',
      durationMs: null,
      rounds: null,
      input: 0,
      output: 0,
      cost: 0,
      rows: [],
      compactions: [],
    }
    for (const event of list) {
      const payload = event.payload ?? {}
      switch (event.type) {
        case 'turn.context':
          turn.contextPayload = payload
          turn.compactions = readCompactions(payload)
          break
        case 'turn.start':
          turn.status = 'running'
          break
        case 'turn.end':
          turn.status = String(payload.status ?? turn.status)
          turn.durationMs = numberOr(payload.duration_ms, turn.durationMs)
          turn.rounds = numberOr(payload.rounds, turn.rounds)
          break
        case 'step.start': {
          const round = Number(payload.round ?? turn.rows.length + 1)
          turn.rows.push({
            kind: 'step',
            round,
            running: true,
            durationMs: null,
            ttftMs: null,
            input: 0,
            output: 0,
            textChars: 0,
            tools: 0,
            finish: null,
            payload,
          })
          break
        }
        case 'step.end': {
          const usage = nested(payload, 'usage')
          const input = Number(usage.input_tokens ?? 0)
          const output = Number(usage.output_tokens ?? 0)
          turn.input += input
          turn.output += output
          const round = Number(payload.round ?? turn.rows.length + 1)
          const existing = turn.rows.find(
            (row) => row.kind === 'step' && row.round === round,
          ) as StepRow | undefined
          if (existing) {
            existing.running = false
            existing.durationMs = numberOr(payload.duration_ms, existing.durationMs)
            existing.ttftMs = numberOr(payload.ttft_ms, existing.ttftMs)
            existing.input = input
            existing.output = output
            existing.textChars = Number(payload.text_chars ?? existing.textChars)
            existing.tools = Number(payload.tool_calls ?? existing.tools)
            existing.finish = payload.finish_reason ? String(payload.finish_reason) : null
            existing.payload = payload
          } else {
            turn.rows.push({
              kind: 'step',
              round,
              running: false,
              durationMs: numberOr(payload.duration_ms, null),
              ttftMs: numberOr(payload.ttft_ms, null),
              input,
              output,
              textChars: Number(payload.text_chars ?? 0),
              tools: Number(payload.tool_calls ?? 0),
              finish: payload.finish_reason ? String(payload.finish_reason) : null,
              payload,
            })
          }
          break
        }
        case 'tool.call': {
          const callId = String(payload.call_id ?? '')
          const existing = toolRows.get(callId)
          if (existing) {
            existing.payload = payload
            existing.arguments = nested(payload, 'arguments')
            break
          }
          const row: ToolRow = {
            kind: 'tool',
            callId,
            name: String(payload.name ?? '工具'),
            arguments: nested(payload, 'arguments'),
            status: resultStatus.get(callId) ?? 'pending',
            durationMs: null,
            exitCode: null,
            path: null,
            added: null,
            removed: null,
            round: Number(payload.round ?? 0),
            payload,
          }
          toolRows.set(callId, row)
          turn.rows.push(row)
          break
        }
        case 'tool.result': {
          const existing = toolRows.get(String(payload.call_id ?? ''))
          const meta = nested(payload, 'meta')
          const row: ToolRow = existing ?? {
            kind: 'tool',
            callId: String(payload.call_id ?? ''),
            name: String(payload.name ?? '工具'),
            arguments: {},
            status: 'ok',
            durationMs: null,
            exitCode: null,
            path: null,
            added: null,
            removed: null,
            round: Number(payload.round ?? 0),
            payload,
          }
          if (!existing) turn.rows.push(row)
          row.status = String(payload.status ?? 'ok')
          row.durationMs = numberOr(payload.duration_ms ?? meta.duration_ms, null)
          row.exitCode = numberOr(meta.exit_code, null)
          row.path = typeof meta.path === 'string' ? meta.path : null
          row.added = numberOr(meta.added, null)
          row.removed = numberOr(meta.removed, null)
          row.payload = payload
          break
        }
        default:
          break
      }
    }
    turns.push(turn)
  }
  return turns
}

/** 轨迹（v2）：turn/step 账本 + 计时总览 + 记录检查器（点行展开）。 */
export function TrajectoryView({ sessionId }: TrajectoryViewProps) {
  const [openRow, setOpenRow] = useState<string | null>(null)
  const eventsQuery = useQuery({
    queryKey: ['trajectory', sessionId],
    queryFn: async () => ({
      // 翻到没有 next_cursor 为止；不能截断多轮会话
      items: await fetchTrajectoryEvents(sessionId ?? ''),
    }),
    enabled: Boolean(sessionId),
    staleTime: 30_000,
    retry: false,
  })
  const [events, setEvents] = useState<SessionEvent[]>([])
  const [live, setLive] = useState(false)
  const liveSeq = useRef(1_000_000)

  useEffect(() => {
    if (!eventsQuery.data) return
    setEvents(eventsQuery.data.items)
    liveSeq.current = Math.max(
      1_000_000,
      ...eventsQuery.data.items.map((event) => event.seq + 1),
    )
  }, [eventsQuery.data])

  useEffect(() => {
    if (!sessionId || !eventsQuery.data) return undefined
    const cursor = Math.max(
      0,
      ...eventsQuery.data.items.map((event) => event.stream_seq ?? 0),
    )
    const controller = new AbortController()
    setLive(false)
    void subscribeSession({
      sessionId,
      after: cursor,
      signal: controller.signal,
      types: TRAJECTORY_EVENT_TYPES.split(','),
      onFrame: (frame) => {
        if (frame.event === 'stream.ready') {
          setLive(true)
          return
        }
        if (!frame.data) return
        let payload: Record<string, unknown>
        try {
          payload = JSON.parse(frame.data) as Record<string, unknown>
        } catch {
          return
        }
        const streamSeq = Number(frame.id)
        const requestId = String(payload.request_id ?? '')
        const turnId = String(payload.turn_id ?? `${sessionId}:${requestId}`)
        const seq = liveSeq.current
        liveSeq.current += 1
        const event: SessionEvent = {
          id: `live_${streamSeq || seq}`,
          session_id: sessionId,
          turn_id: turnId,
          seq,
          stream_seq: Number.isFinite(streamSeq) ? streamSeq : 0,
          type: frame.event,
          payload,
          created_at: new Date().toISOString(),
        }
        setEvents((prev) => {
          if (
            prev.some(
              (item) => item.stream_seq === event.stream_seq && item.type === event.type,
            )
          ) {
            return prev
          }
          return [...prev, event]
        })
      },
      onRetry: () => setLive(false),
    })
    return () => {
      controller.abort()
      setLive(false)
    }
  }, [sessionId, eventsQuery.data])

  const turns = useMemo(() => buildTurns(events), [events])

  const summary = useMemo(() => {
    let llmMs = 0
    let toolMs = 0
    let ttftSum = 0
    let ttftCount = 0
    for (const turn of turns) {
      for (const row of turn.rows) {
        if (row.kind === 'step') {
          llmMs += row.durationMs ?? 0
          if (row.ttftMs !== null) {
            ttftSum += row.ttftMs
            ttftCount += 1
          }
        } else {
          toolMs += row.durationMs ?? 0
        }
      }
    }
    return { llmMs, toolMs, ttft: ttftCount ? Math.round(ttftSum / ttftCount) : 0 }
  }, [turns])

  if (!sessionId) {
    return <p className="flex flex-1 items-center justify-center text-13 text-ink-3">先选一个会话。</p>
  }
  if (eventsQuery.isLoading) {
    return <p className="flex flex-1 items-center justify-center text-13 text-ink-3">正在读取轨迹…</p>
  }
  if (eventsQuery.isError) {
    return (
      <p className="flex flex-1 items-center justify-center text-13 text-bad">
        {eventsQuery.error instanceof Error ? eventsQuery.error.message : '读取轨迹失败'}
      </p>
    )
  }
  if (turns.length === 0) {
    return (
      <p className="flex flex-1 items-center justify-center text-13 text-ink-3">
        这个会话还没有生成记录。
      </p>
    )
  }

  return (
    <div
      data-testid="trajectory-scroll"
      className="mx-auto flex w-full max-w-3xl min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain px-5 py-4 pb-[max(16px,env(safe-area-inset-bottom))] [&>*]:shrink-0"
    >
      <div className="flex items-center justify-end gap-1.5 text-11 text-ink-3">
        <span
          className={`h-1.5 w-1.5 rounded-full ${live ? 'bg-ok' : 'bg-ink-3/40'}`}
        />
        {live ? '实时轨迹' : '历史轨迹'}
      </div>
      <div className="grid grid-cols-3 gap-2">
        <Stat label="LLM 时间" value={formatDuration(summary.llmMs)} />
        <Stat label="工具时间" value={formatDuration(summary.toolMs)} />
        <Stat label="平均首字节" value={formatDuration(summary.ttft)} />
      </div>

      {events.length >= TRAJECTORY_MAX_EVENTS ? (
        <p className="rounded-[var(--radius-control)] border border-warn/30 bg-warn-soft px-3 py-2 text-12 text-warn">
          这段会话的轨迹超过 {TRAJECTORY_MAX_EVENTS} 条事件，当前只加载了前{' '}
          {TRAJECTORY_MAX_EVENTS} 条；更晚的轮次请用顶栏轮次导航跳转。
        </p>
      ) : null}

      {turns.map((turn) => (
        <section key={turn.turnId} className="flex flex-col">
          <div className="flex items-center gap-2 py-1 text-12 text-ink-3">
            <span className="h-px flex-1 bg-line" />
            <span className="tnum">
              Turn {turn.index} · {formatDuration(turn.durationMs)} ·{' '}
              <span className={turn.status === 'completed' ? 'text-ok' : 'text-warn'}>
                {statusLabel(turn.status)}
              </span>
            </span>
            <span className="h-px flex-1 bg-line" />
          </div>
          <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
            {turn.rows.length === 0 ? (
              <p className="px-3 py-2 text-13 text-ink-3">这一轮没有 step 记录。</p>
            ) : (
              turn.rows.map((row) => {
                const key = `${turn.turnId}:${row.kind}:${row.kind === 'step' ? row.round : row.callId}`
                const open = openRow === key
                return (
                  <div key={key} className="border-b border-line last:border-b-0">
                    <button
                      type="button"
                      onClick={() => setOpenRow(open ? null : key)}
                      aria-expanded={open}
                      className="flex min-h-9 w-full items-center gap-2 px-3 py-1.5 text-left text-13 hover:bg-surface-2"
                    >
                      <span className="tnum w-14 shrink-0 text-12 text-ink-3">
                        {row.kind === 'step' ? `step ${row.round}` : 'tool'}
                      </span>
                      {row.kind === 'step' ? (
                        <>
                          <span className="min-w-0 flex-1 truncate text-ink-2">
                            {row.running ? (
                              <span className="text-warn">生成中…</span>
                            ) : (
                              'LLM 请求'
                            )}
                          </span>
                          <span className="tnum shrink-0 text-12 text-ink-3">
                            {row.running ? (
                              '等待模型返回'
                            ) : (
                              <>
                                {formatDuration(row.durationMs)}
                                {row.ttftMs !== null ? ` · ttft ${formatDuration(row.ttftMs)}` : ''}
                                {` · ${formatTokens(row.input)}→${formatTokens(row.output)}`}
                              </>
                            )}
                          </span>
                        </>
                      ) : (
                        <>
                          <span className="shrink-0 font-medium text-ink">{row.name}</span>
                          <span className="min-w-0 flex-1 truncate font-mono text-12 text-ink-3">
                            {row.path ?? primaryArg(row.arguments)}
                          </span>
                          {row.added !== null ? (
                            <span className="tnum shrink-0 text-12 text-ok">+{row.added}</span>
                          ) : null}
                          {row.removed !== null ? (
                            <span className="tnum shrink-0 text-12 text-bad">−{row.removed}</span>
                          ) : null}
                          {row.exitCode !== null ? (
                            <span
                              className={`tnum shrink-0 text-12 ${
                                row.exitCode === 0 ? 'text-ok' : 'text-bad'
                              }`}
                            >
                              exit {row.exitCode}
                            </span>
                          ) : null}
                          <span className="tnum shrink-0 text-12 text-ink-3">
                            {formatDuration(row.durationMs)}
                          </span>
                          <span
                            className={`shrink-0 text-12 ${
                              row.status === 'ok' ? 'text-ok' : row.status === 'pending' ? 'text-warn' : 'text-bad'
                            }`}
                          >
                            {row.status}
                          </span>
                        </>
                      )}
                      <ChevronIcon
                        className={`h-3.5 w-3.5 shrink-0 text-ink-3 transition-transform duration-150 ${
                          open ? 'rotate-180' : ''
                        }`}
                      />
                    </button>
                    {open ? (
                      <div className="border-t border-line bg-surface-2 px-3 py-2">
                        <p className="mb-1 text-12 text-ink-3">记录检查器</p>
                        <pre className="ade-diff max-h-64 overflow-auto text-ink-2">
                          {JSON.stringify(row.payload, null, 2)}
                        </pre>
                      </div>
                    ) : null}
                  </div>
                )
              })
            )}
            {turn.compactions.length > 0 ? (
              <CompactionBlock compactions={turn.compactions} />
            ) : null}
          </div>
          <p className="tnum px-1 py-1 text-right text-12 text-ink-3">
            本轮 {formatTokens(turn.input)} in · {formatTokens(turn.output)} out
            {turn.rounds ? ` · ${turn.rounds} 步` : ''}
          </p>
        </section>
      ))}
    </div>
  )
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-[var(--radius-card)] border border-line bg-surface px-3 py-2">
      <div className="text-12 text-ink-3">{label}</div>
      <div className="tnum text-15 font-semibold text-ink">{value}</div>
    </div>
  )
}

function layerNumber(layers: Record<string, unknown> | null, key: string): number {
  if (!layers) return 0
  const value = layers[key]
  return typeof value === 'number' && Number.isFinite(value) ? value : 0
}

/** 压缩留痕：一行摘要 + 展开后的逐次明细（HLCC 的 pins/handles/dedup 都在这）。 */
function CompactionBlock({ compactions }: { compactions: CompactionView[] }) {
  const [open, setOpen] = useState(false)
  const pins = compactions.reduce((sum, item) => sum + layerNumber(item.layers, 'pins'), 0)
  const handles = compactions.reduce(
    (sum, item) => sum + layerNumber(item.layers, 'handles'),
    0,
  )
  const dedup = compactions.reduce((sum, item) => sum + layerNumber(item.layers, 'dedup'), 0)
  const replay = compactions.some((item) => item.layers?.summary_replay === true)
  const latest = compactions[compactions.length - 1]
  const tail = [
    latest.before !== null && latest.after !== null
      ? `${formatTokens(latest.before)}→${formatTokens(latest.after)}`
      : null,
    pins ? `钉住 ${pins}` : null,
    handles ? `句柄 ${handles}` : null,
    dedup ? `去重 ${dedup}` : null,
    replay ? '热前缀 ✓' : latest.summarized ? '摘要' : '截断',
  ]
    .filter(Boolean)
    .join(' · ')
  return (
    <div className="border-t border-line">
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        className="flex min-h-9 w-full items-center gap-2 px-3 py-1.5 text-left text-13 hover:bg-surface-2"
      >
        <span className="tnum w-14 shrink-0 text-12 text-ink-3">压缩</span>
        <span className="min-w-0 flex-1 truncate text-ink-2">
          压缩 {compactions.length} 次
        </span>
        <span className="tnum shrink-0 text-12 text-ink-3">{tail}</span>
        <ChevronIcon
          className={`h-3.5 w-3.5 shrink-0 text-ink-3 transition-transform duration-150 ${
            open ? 'rotate-180' : ''
          }`}
        />
      </button>
      {open ? (
        <div className="border-t border-line bg-surface-2 px-3 py-2">
          {compactions.map((item, index) => (
            <div
              key={`${item.trigger}:${index}`}
              className="flex flex-wrap gap-x-3 gap-y-0.5 py-0.5 text-12 text-ink-3"
            >
              <span className="text-ink-2">
                #{index + 1} {item.trigger}
              </span>
              <span className="tnum">
                {item.before !== null ? formatTokens(item.before) : '—'}→
                {item.after !== null ? formatTokens(item.after) : '—'}
              </span>
              <span className="tnum">
                裁 {item.dropped} / 留 {item.kept}
              </span>
              <span className="tnum">
                窗口 {item.window !== null ? formatTokens(item.window) : '—'}
                {item.windowSource ? `（${item.windowSource}）` : ''}
              </span>
              <span>{item.summarized ? `摘要 ${item.summaryChars} 字` : '未摘要'}</span>
              {item.layers ? (
                <span className="tnum">
                  {formatLayers(item.layers)}
                </span>
              ) : null}
            </div>
          ))}
        </div>
      ) : null}
    </div>
  )
}

/** layers 里值得展示的几项（其余留在事件原始 payload 里）。 */
function formatLayers(layers: Record<string, unknown>): string {
  const keys = [
    'pins',
    'handles',
    'dedup',
    'summary_items',
    'ledger_chars',
    'fallback',
  ] as const
  const parts: string[] = []
  for (const key of keys) {
    const value = layers[key]
    if (value === undefined || value === null || value === '' || value === 0) continue
    parts.push(`${key}=${String(value)}`)
  }
  if (layers.summary_replay === true) parts.push('summary_replay=on')
  return parts.join(' · ')
}

function statusLabel(status: string): string {
  if (status === 'running') return '进行中'
  if (status === 'completed') return '完成'
  if (status === 'failed') return '失败'
  if (status === 'cancelled') return '已取消'
  if (status === 'interrupted') return '已中断'
  if (status === 'stalled') return '已停滞'
  return status
}

function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return '—'
  if (ms < 1000) return `${ms}ms`
  return `${(ms / 1000).toFixed(1)}s`
}

function primaryArg(arguments_: Record<string, unknown>): string {
  for (const key of ['path', 'command', 'pattern']) {
    const value = arguments_[key]
    if (typeof value === 'string') {
      return value.length > 48 ? `${value.slice(0, 48)}…` : value
    }
  }
  return ''
}

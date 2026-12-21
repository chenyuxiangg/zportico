import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '../../api/client'

const STATUS_STYLE: Record<string, string> = {
  Pending: 'border-line-strong text-ink-3',
  Ready: 'border-accent text-accent',
  Running: 'border-warn text-warn',
  WaitingHuman: 'border-warn text-warn',
  Completed: 'border-ok text-ok',
  Crashed: 'border-bad text-bad',
  TimedOut: 'border-warn text-warn',
  Cancelled: 'border-line text-ink-3',
  Skipped: 'border-dashed border-line text-ink-3',
}

function renderValue(value: unknown): string {
  if (value === undefined || value === null) return '（无）'
  if (typeof value === 'string') return value
  return JSON.stringify(value, null, 2)
}

/**
 * 会话图运行态条：轮询 `/sessions/{id}/graph`，按节点状态着色；
 * 点击节点展开状态/尝试/错误/产出；有 WaitingHuman 节点时提供采纳/驳回 + 答案输入。
 * 措辞与工具审批分开：这里判的是「这个节点算不算数」，审批那边判的是
 * 「准不准执行」——都用「批准」会让人以为在同一个地方点两次。
 * 未绑定图（快照为 null）时不渲染。
 */
export function GraphPanel({ sessionId }: { sessionId: string | null }) {
  const queryClient = useQueryClient()
  const [selected, setSelected] = useState<string | null>(null)
  const [answer, setAnswer] = useState('')
  const [busy, setBusy] = useState(false)
  const { data } = useQuery({
    queryKey: ['session-graph', sessionId],
    queryFn: () => (sessionId ? api.getSessionGraph(sessionId) : Promise.resolve(null)),
    enabled: Boolean(sessionId),
    refetchInterval: 2500,
  })
  if (!data) return null
  const nodes = Object.entries(data.nodes)
  const edges = Object.entries(data.edges)
  const detail = selected ? data.nodes[selected] : null
  const waiting = nodes.find(([, node]) => node.status === 'WaitingHuman')

  const decide = async (decision: 'approved' | 'rejected') => {
    if (!sessionId || !waiting) return
    setBusy(true)
    try {
      await api.decideGraphNode(sessionId, waiting[0], decision, answer || undefined)
      setAnswer('')
      await queryClient.invalidateQueries({ queryKey: ['session-graph', sessionId] })
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="border-b border-line bg-surface px-4 py-2" aria-label="图模型进度">
      <div className="mb-1 flex flex-wrap items-center gap-2 text-[11.5px] text-ink-3">
        <span className="font-medium text-ink-2">图：{data.graph_id}</span>
        <span>·</span>
        <span>{data.run_status}</span>
        {data.usage ? (
          <span className="ml-auto">
            tokens {data.usage.input_tokens + data.usage.output_tokens}
            {data.usage.cost_usd != null ? ` · $${data.usage.cost_usd.toFixed(4)}` : ''}
          </span>
        ) : null}
      </div>
      <div className="flex flex-wrap gap-1.5">
        {nodes.map(([id, node]) => (
          <button
            key={id}
            type="button"
            onClick={() => setSelected(selected === id ? null : id)}
            className={`inline-flex cursor-pointer items-center gap-1 rounded-[6px] border bg-transparent px-1.5 py-0.5 text-[11px] transition-colors hover:brightness-95 ${
              STATUS_STYLE[node.status] ?? STATUS_STYLE.Pending
            } ${selected === id ? 'ring-1 ring-accent' : ''}`}
            title={node.error ? `${id}: ${node.error}` : `${id}: ${node.status}`}
            aria-pressed={selected === id}
          >
            {id}
            <span className="text-[9.5px] opacity-70">{node.status}</span>
          </button>
        ))}
      </div>
      {detail ? (
        <div className="mt-2 rounded-md border border-line bg-surface-2 p-2 text-[11.5px] text-ink-2">
          <div className="mb-1 font-medium text-ink">
            {selected} · {detail.status} · attempt {detail.attempt}
          </div>
          {detail.error ? <div className="mb-1 break-all text-bad">error: {detail.error}</div> : null}
          <div className="mb-0.5 text-[10.5px] text-ink-3">产出</div>
          <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-all text-[11px] text-ink-2">
            {renderValue(detail.output)}
          </pre>
        </div>
      ) : null}
      {waiting ? (
        <div className="mt-2 flex flex-wrap items-center gap-2 rounded-md border border-warn/40 bg-warn-soft/40 p-2 text-[11.5px] text-ink-2">
          <span className="font-medium text-ink">{waiting[0]}</span>
          <span className="text-ink-3">{waiting[1].question ?? '等待人工决策'}</span>
          <input
            value={answer}
            onChange={(event) => setAnswer(event.target.value)}
            placeholder="回答（可选）"
            className="min-w-0 flex-1 rounded border border-line bg-surface px-2 py-1 text-[11.5px] text-ink outline-none"
          />
          <button
            type="button"
            disabled={busy}
            onClick={() => void decide('approved')}
            className="rounded bg-[#16181d] px-2 py-1 text-[11.5px] text-white disabled:opacity-50"
          >
            采纳
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void decide('rejected')}
            className="rounded border border-line px-2 py-1 text-[11.5px] text-bad disabled:opacity-50"
          >
            驳回
          </button>
        </div>
      ) : null}
      {edges.length > 0 ? (
        <div className="mt-1.5 flex flex-wrap gap-x-2 gap-y-0.5 text-[10.5px] text-ink-3">
          {edges.map(([id, edge]) => (
            <span key={id} className={edge.delivered ? 'text-ok' : 'text-ink-3'}>
              {id}
              {edge.delivered ? ' ✓' : ' ·'}
            </span>
          ))}
        </div>
      ) : null}
    </section>
  )
}

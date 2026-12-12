import { useQuery } from '@tanstack/react-query'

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

/**
 * 会话图运行态条：轮询 `/sessions/{id}/graph`，按节点状态着色。
 * 未绑定图（快照为 null）时不渲染。
 */
export function GraphPanel({ sessionId }: { sessionId: string | null }) {
  const { data } = useQuery({
    queryKey: ['session-graph', sessionId],
    queryFn: () => (sessionId ? api.getSessionGraph(sessionId) : Promise.resolve(null)),
    enabled: Boolean(sessionId),
    refetchInterval: 2500,
  })
  if (!data) return null
  const nodes = Object.entries(data.nodes)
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
          <span
            key={id}
            className={`inline-flex items-center gap-1 rounded-[6px] border px-1.5 py-0.5 text-[11px] ${
              STATUS_STYLE[node.status] ?? STATUS_STYLE.Pending
            }`}
            title={node.error ? `${id}: ${node.error}` : `${id}: ${node.status}`}
          >
            {id}
            <span className="text-[9.5px] opacity-70">{node.status}</span>
          </span>
        ))}
      </div>
    </section>
  )
}

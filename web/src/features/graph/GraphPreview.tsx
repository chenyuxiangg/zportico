import { useMemo } from 'react'

const NODE_W = 150
const NODE_H = 46
const GAP_X = 50
const Y = 24

interface Parsed {
  nodes: Array<{ id: string; type: string; name: string }>
  edges: Array<{ from: string; to: string }>
}

function parseGraph(text: string): Parsed | null {
  try {
    const data = JSON.parse(text) as { nodes?: unknown; edges?: unknown }
    if (!Array.isArray(data.nodes)) return null
    const nodes = (data.nodes as unknown[])
      .filter((node): node is Record<string, unknown> => !!node && typeof node === 'object')
      .map((node) => ({
        id: String(node.id ?? ''),
        type: String(node.type ?? 'step'),
        name: String(node.name ?? ''),
      }))
      .filter((node) => node.id)
    const edges = Array.isArray(data.edges)
      ? (data.edges as unknown[])
          .filter((edge): edge is Record<string, unknown> => !!edge && typeof edge === 'object')
          .map((edge) => ({ from: String(edge.from ?? ''), to: String(edge.to ?? '') }))
          .filter((edge) => edge.from && edge.to)
      : []
    return { nodes, edges }
  } catch {
    return null
  }
}

const TYPE_COLOR: Record<string, string> = {
  enter: '#4176e6',
  end: '#7c7a72',
  step: '#1a7f4b',
  subgraph: '#a05c00',
}

/** 只读图预览：按节点声明顺序横向布局，画边与类型色。 */
export function GraphPreview({ text }: { text: string }) {
  const parsed = useMemo(() => parseGraph(text), [text])
  if (!parsed) {
    return <div className="border-t border-line bg-surface p-3 text-[11.5px] text-ink-3">JSON 无效，无法预览</div>
  }
  const index = new Map(parsed.nodes.map((node, i) => [node.id, i]))
  const width = Math.max(parsed.nodes.length * (NODE_W + GAP_X) + GAP_X, 320)
  return (
    <div className="overflow-auto border-t border-line bg-surface p-2" aria-label="图预览">
      <svg width={width} height={NODE_H + 2 * Y + 16} role="img" aria-label="图预览">
        <defs>
          <marker
            id="graph-preview-arrow"
            viewBox="0 0 10 10"
            refX="9"
            refY="5"
            markerWidth="6"
            markerHeight="6"
            orient="auto-start-reverse"
          >
            <path d="M0,0 L10,5 L0,10 z" fill="#9aa0ad" />
          </marker>
        </defs>
        {parsed.edges.map((edge, i) => {
          const from = index.get(edge.from)
          const to = index.get(edge.to)
          if (from === undefined || to === undefined) return null
          const x1 = GAP_X / 2 + from * (NODE_W + GAP_X) + NODE_W
          const x2 = GAP_X / 2 + to * (NODE_W + GAP_X)
          const y = Y + NODE_H / 2
          return (
            <line
              key={i}
              x1={x1}
              y1={y}
              x2={x2}
              y2={y}
              stroke="#b9bfca"
              strokeWidth={1.4}
              markerEnd="url(#graph-preview-arrow)"
            />
          )
        })}
        {parsed.nodes.map((node, i) => {
          const x = GAP_X / 2 + i * (NODE_W + GAP_X)
          return (
            <g key={node.id}>
              <rect
                x={x}
                y={Y}
                width={NODE_W}
                height={NODE_H}
                rx={8}
                fill="#fff"
                stroke={TYPE_COLOR[node.type] ?? '#b9bfca'}
                strokeWidth={1.4}
              />
              <text x={x + 10} y={Y + 19} fontSize={11} fill="#14171e" fontWeight={600}>
                {node.id}
              </text>
              <text x={x + 10} y={Y + 35} fontSize={9.5} fill="#7c7a72">
                {node.type}
                {node.name ? ` · ${node.name}` : ''}
              </text>
            </g>
          )
        })}
      </svg>
    </div>
  )
}

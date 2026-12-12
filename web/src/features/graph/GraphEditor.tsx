import { useRef, useState } from 'react'

const NODE_W = 150
const NODE_H = 58

const TYPE_COLOR: Record<string, string> = {
  enter: '#4176e6',
  end: '#7c7a72',
  step: '#1a7f4b',
  subgraph: '#a05c00',
}

const NODE_TYPES = ['step', 'subgraph', 'enter', 'end'] as const

/** 位置只存 UI，按「图 id:节点 id」缓存在本会话，切换模式不丢布局。 */
const POSITION_CACHE = new Map<string, Position>()

interface GraphDoc {
  [key: string]: unknown
  nodes: Array<Record<string, unknown>>
  edges: Array<Record<string, unknown>>
}

interface Position {
  x: number
  y: number
}

function parseDoc(value: string): GraphDoc | null {
  try {
    const data = JSON.parse(value) as Record<string, unknown>
    if (!Array.isArray(data.nodes)) return null
    return {
      ...data,
      nodes: data.nodes as Array<Record<string, unknown>>,
      edges: Array.isArray(data.edges) ? (data.edges as Array<Record<string, unknown>>) : [],
    }
  } catch {
    return null
  }
}

function defaultPosition(index: number): Position {
  return { x: 40 + (index % 6) * 190, y: 40 + Math.floor(index / 6) * 110 }
}

function nodeId(node: Record<string, unknown>): string {
  return String(node.id ?? '')
}

function edgeEndpoints(edge: Record<string, unknown>): { from: string; to: string } {
  return { from: String(edge.from ?? ''), to: String(edge.to ?? '') }
}

interface GraphEditorProps {
  /** 初始 JSON（只在挂载时解析；外部改变时用 key 重挂载）。 */
  value: string
  onChange: (text: string) => void
}

/**
 * 拖拽式图编辑器：节点可拖动定位（位置只存 UI，不进 JSON）、点击选中后用
 * 属性面板改类型/名称/步骤、连线模式点两次节点建边、可加删节点。
 * JSON 文本始终是保存的唯一真相源。
 */
export function GraphEditor({ value, onChange }: GraphEditorProps) {
  const [doc, setDoc] = useState<GraphDoc | null>(() => parseDoc(value))
  const [positions, setPositions] = useState<Record<string, Position>>(() => {
    const parsed = parseDoc(value)
    const graphId = String(parsed?.id ?? '')
    const next: Record<string, Position> = {}
    parsed?.nodes.forEach((node, index) => {
      const id = nodeId(node)
      next[id] = POSITION_CACHE.get(`${graphId}:${id}`) ?? defaultPosition(index)
    })
    return next
  })
  const [selected, setSelected] = useState<string | null>(null)
  const [connectFrom, setConnectFrom] = useState<string | null>(null)
  const dragRef = useRef<{ id: string; dx: number; dy: number; moved: boolean } | null>(null)
  const canvasRef = useRef<HTMLDivElement | null>(null)

  if (!doc) {
    if (value.trim() === '') {
      return (
        <div className="flex flex-1 items-center justify-center p-6 text-center text-[12px] text-ink-3">
          从左侧选择一个图模型，或点「+ 新建」创建。
        </div>
      )
    }
    return (
      <div className="flex-1 overflow-auto p-3">
        <p className="text-[12px] text-bad">JSON 无效，无法可视化；请先切到 JSON 修正。</p>
        <pre className="mt-2 whitespace-pre-wrap text-[11px] text-ink-3">{value}</pre>
      </div>
    )
  }

  const nodes = doc.nodes
  const edges = doc.edges
  const graphId = String(doc.id ?? '')
  const selectedNode = selected ? nodes.find((node) => nodeId(node) === selected) : undefined
  const nodeIds = new Map(nodes.map((node, index) => [nodeId(node), index]))

  const defaultPositionFor = (id: string) =>
    positions[id] ?? defaultPosition(nodeIds.get(id) ?? 0)

  const commit = (next: GraphDoc) => {
    setDoc(next)
    onChange(JSON.stringify(next, null, 2))
  }

  const patchNode = (id: string, patch: Record<string, unknown>) => {
    commit({
      ...doc,
      nodes: nodes.map((node) => (nodeId(node) === id ? { ...node, ...patch } : node)),
    })
  }

  const addNode = () => {
    let index = nodes.length + 1
    let id = `node_${index}`
    const taken = new Set(nodes.map(nodeId))
    while (taken.has(id)) {
      index += 1
      id = `node_${index}`
    }
    const position = defaultPosition(nodes.length)
    setPositions((prev) => ({ ...prev, [id]: position }))
    POSITION_CACHE.set(`${graphId}:${id}`, position)
    commit({
      ...doc,
      nodes: [
        ...nodes,
        {
          id,
          type: 'step',
          name: '',
          step: '',
          inputs: [{ port: 'in' }],
          outputs: [{ port: 'out' }],
        },
      ],
    })
    setSelected(id)
  }

  const deleteSelected = () => {
    if (!selected) return
    commit({
      ...doc,
      nodes: nodes.filter((node) => nodeId(node) !== selected),
      edges: edges.filter((edge) => {
        const { from, to } = edgeEndpoints(edge)
        return from !== selected && to !== selected
      }),
    })
    setSelected(null)
    setConnectFrom(null)
  }

  const removeEdge = (index: number) => {
    commit({ ...doc, edges: edges.filter((_, i) => i !== index) })
  }

  const startDrag = (event: React.PointerEvent, node: Record<string, unknown>) => {
    const id = nodeId(node)
    const rect = canvasRef.current?.getBoundingClientRect()
    const position = defaultPositionFor(id)
    if (!rect) return
    dragRef.current = {
      id,
      dx: event.clientX - rect.left - position.x,
      dy: event.clientY - rect.top - position.y,
      moved: false,
    }
    ;(event.currentTarget as HTMLElement).setPointerCapture(event.pointerId)
  }

  const moveDrag = (event: React.PointerEvent) => {
    const drag = dragRef.current
    if (!drag) return
    const rect = canvasRef.current?.getBoundingClientRect()
    if (!rect) return
    drag.moved = true
    const x = Math.max(0, event.clientX - rect.left - drag.dx)
    const y = Math.max(0, event.clientY - rect.top - drag.dy)
    setPositions((prev) => {
      const next = { ...prev, [drag.id]: { x, y } }
      POSITION_CACHE.set(`${graphId}:${drag.id}`, { x, y })
      return next
    })
  }

  const endDrag = () => {
    const drag = dragRef.current
    dragRef.current = null
    if (!drag) return
    if (drag.moved) return
    // 点击（未拖动）：连线模式选中源/目标，否则选中节点
    if (connectFrom) {
      if (connectFrom !== drag.id) {
        const exists = edges.some((edge) => {
          const { from, to } = edgeEndpoints(edge)
          return from === connectFrom && to === drag.id
        })
        if (!exists) {
          commit({ ...doc, edges: [...edges, { from: connectFrom, to: drag.id }] })
        }
      }
      setConnectFrom(null)
    } else {
      setSelected(drag.id)
    }
  }

  const maxX = Math.max(0, ...nodes.map((node) => defaultPositionFor(nodeId(node)).x))
  const maxY = Math.max(0, ...nodes.map((node) => defaultPositionFor(nodeId(node)).y))
  const width = Math.max(720, maxX + NODE_W + 80)
  const height = Math.max(360, maxY + NODE_H + 80)

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex items-center gap-2 border-b border-line px-2 py-1.5 text-[11.5px]">
        <button
          type="button"
          onClick={addNode}
          className="rounded border border-line px-2 py-1 text-ink-2 hover:bg-surface-2"
        >
          + 节点
        </button>
        <button
          type="button"
          onClick={() => setConnectFrom(connectFrom ? null : selected)}
          disabled={!connectFrom && !selected}
          className={`rounded border px-2 py-1 ${
            connectFrom ? 'border-accent text-accent' : 'border-line text-ink-2 hover:bg-surface-2'
          } disabled:opacity-40`}
          title="先选中源节点，点「连线」，再点目标节点"
        >
          {connectFrom ? '点目标节点完成连线…' : '连线'}
        </button>
        <button
          type="button"
          onClick={deleteSelected}
          disabled={!selected}
          className="rounded border border-line px-2 py-1 text-bad disabled:opacity-40"
        >
          删除选中
        </button>
        <span className="ml-auto text-ink-3">
          {nodes.length} 节点 · {edges.length} 边
        </span>
      </div>
      <div className="relative min-h-0 flex-1 overflow-auto bg-surface">
        <div ref={canvasRef} className="relative" style={{ width, height }}>
          <svg className="pointer-events-none absolute inset-0" width={width} height={height}>
            <defs>
              <marker
                id="graph-editor-arrow"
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
            {edges.map((edge, index) => {
              const { from, to } = edgeEndpoints(edge)
              const a = defaultPositionFor(from)
              const b = defaultPositionFor(to)
              return (
                <line
                  key={index}
                  x1={a.x + NODE_W}
                  y1={a.y + NODE_H / 2}
                  x2={b.x}
                  y2={b.y + NODE_H / 2}
                  stroke="#b9bfca"
                  strokeWidth={1.4}
                  markerEnd="url(#graph-editor-arrow)"
                />
              )
            })}
          </svg>
          {nodes.map((node) => {
            const id = nodeId(node)
            const type = String(node.type ?? 'step')
            const position = defaultPositionFor(id)
            const isSelected = selected === id
            return (
              <div
                key={id}
                onPointerDown={(event) => startDrag(event, node)}
                onPointerMove={moveDrag}
                onPointerUp={endDrag}
                style={{
                  position: 'absolute',
                  left: position.x,
                  top: position.y,
                  width: NODE_W,
                  height: NODE_H,
                  borderColor: TYPE_COLOR[type] ?? '#b9bfca',
                  touchAction: 'none',
                }}
                className={`cursor-grab select-none rounded-lg border-2 bg-white px-2 py-1 shadow-sm ${
                  isSelected ? 'ring-2 ring-accent' : ''
                } ${connectFrom === id ? 'outline outline-2 outline-warn' : ''}`}
              >
                <div className="truncate text-[11.5px] font-semibold text-ink">
                  {id}
                </div>
                <div className="truncate text-[9.5px] text-ink-3">
                  {type}
                  {node.name ? ` · ${node.name}` : ''}
                </div>
              </div>
            )
          })}
        </div>
      </div>
      {edges.length > 0 ? (
        <div className="flex flex-wrap gap-1 border-t border-line px-2 py-1 text-[10.5px] text-ink-3">
          {edges.map((edge, index) => {
            const { from, to } = edgeEndpoints(edge)
            return (
              <button
                key={index}
                type="button"
                onClick={() => removeEdge(index)}
                title="点击删除这条边"
                className="rounded border border-line px-1.5 py-0.5 hover:border-bad hover:text-bad"
              >
                {from}→{to} ×
              </button>
            )
          })}
        </div>
      ) : null}
      {selectedNode ? (
        <div className="grid grid-cols-2 gap-2 border-t border-line bg-surface-2 px-2 py-2 text-[11.5px]">
          <label className="flex flex-col gap-0.5">
            <span className="text-[10.5px] text-ink-3">类型</span>
            <select
              value={String(selectedNode.type ?? 'step')}
              onChange={(event) => patchNode(String(selectedNode.id ?? ''), { type: event.target.value })}
              className="rounded border border-line bg-surface px-1.5 py-1 text-[11.5px]"
            >
              {NODE_TYPES.map((type) => (
                <option key={type} value={type}>
                  {type}
                </option>
              ))}
            </select>
          </label>
          <label className="flex flex-col gap-0.5">
            <span className="text-[10.5px] text-ink-3">名称</span>
            <input
              value={String(selectedNode.name ?? '')}
              onChange={(event) => patchNode(String(selectedNode.id ?? ''), { name: event.target.value })}
              className="rounded border border-line bg-surface px-1.5 py-1 text-[11.5px]"
            />
          </label>
          <label className="col-span-2 flex flex-col gap-0.5">
            <span className="text-[10.5px] text-ink-3">步骤 step</span>
            <textarea
              value={String(selectedNode.step ?? '')}
              onChange={(event) => patchNode(String(selectedNode.id ?? ''), { step: event.target.value })}
              rows={3}
              className="resize-none rounded border border-line bg-surface px-1.5 py-1 text-[11.5px]"
            />
          </label>
        </div>
      ) : null}
    </div>
  )
}

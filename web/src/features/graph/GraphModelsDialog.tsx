import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '../../api/client'
import { GraphEditor } from './GraphEditor'
import { GraphPreview } from './GraphPreview'

interface GraphModelsDialogProps {
  open: boolean
  onClose: () => void
}

const NEW_GRAPH_TEMPLATE = JSON.stringify(
  {
    id: 'new_graph',
    version: '1.0',
    name: '',
    review: { enabled: true },
    nodes: [
      { id: 'enter', type: 'enter' },
      { id: 'end', type: 'end', inputs: [{ port: 'in' }] },
    ],
    edges: [{ from: 'enter', to: 'end' }],
  },
  null,
  2,
)

/**
 * 图模型编辑器：左侧图资产列表；右侧「可视化」（拖拽/连线/属性）与「JSON」两种模式，
 * 二者共享同一份文本，保存走 POST/PUT /graph-models。
 */
export function GraphModelsDialog({ open, onClose }: GraphModelsDialogProps) {
  const queryClient = useQueryClient()
  const modelsQuery = useQuery({
    queryKey: ['graph-models'],
    queryFn: api.listGraphModels,
    enabled: open,
  })
  const [selected, setSelected] = useState<string | null>(null)
  const [text, setText] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [mode, setMode] = useState<'visual' | 'json'>('visual')
  const [editorKey, setEditorKey] = useState(0)

  const models = modelsQuery.data?.models ?? []

  useEffect(() => {
    if (!open) return
    setSelected(null)
    setText('')
    setError(null)
    setEditorKey((key) => key + 1)
  }, [open])

  const load = async (id: string) => {
    setSelected(id)
    setError(null)
    try {
      const detail = await api.getGraphModel(id)
      setText(JSON.stringify(JSON.parse(detail.dsl_json), null, 2))
      setEditorKey((key) => key + 1)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载失败')
    }
  }

  const save = async () => {
    setBusy(true)
    setError(null)
    try {
      const body = JSON.parse(text) as unknown
      if (selected) {
        await api.updateGraphModel(selected, body)
      } else {
        const created = await api.createGraphModel(body)
        setSelected(created.id)
      }
      await queryClient.invalidateQueries({ queryKey: ['graph-models'] })
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setBusy(false)
    }
  }

  const remove = async () => {
    if (!selected) return
    setBusy(true)
    setError(null)
    try {
      await api.deleteGraphModel(selected)
      setSelected(null)
      setText('')
      await queryClient.invalidateQueries({ queryKey: ['graph-models'] })
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除失败')
    } finally {
      setBusy(false)
    }
  }

  if (!open) return null
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4">
      <div className="flex h-[80vh] w-full max-w-4xl overflow-hidden rounded-lg border border-line bg-surface shadow-pop">
        <aside className="flex w-56 shrink-0 flex-col border-r border-line bg-surface-2">
          <div className="flex items-center justify-between border-b border-line px-3 py-2">
            <span className="text-13 font-medium text-ink">图模型</span>
            <button
              type="button"
              onClick={onClose}
              className="text-12 text-ink-3 hover:text-ink"
            >
              关闭
            </button>
          </div>
          <div className="flex-1 overflow-auto p-2">
            <button
              type="button"
              onClick={() => {
                setSelected(null)
                setText(NEW_GRAPH_TEMPLATE)
                setError(null)
                setEditorKey((key) => key + 1)
              }}
              className="mb-2 w-full rounded border border-line bg-surface px-2 py-1 text-left text-12 text-ink-2 hover:bg-surface-2"
            >
              + 新建
            </button>
            {models.map((model) => (
              <button
                key={model.id}
                type="button"
                onClick={() => void load(model.id)}
                className={`mb-1 block w-full truncate rounded px-2 py-1 text-left text-12 ${
                  selected === model.id ? 'bg-accent/10 text-accent' : 'text-ink-2 hover:bg-surface'
                }`}
              >
                {model.name || model.id}
                <span className="ml-1 text-[10px] text-ink-3">{model.node_count} 节点</span>
              </button>
            ))}
            {models.length === 0 ? (
              <p className="px-1 text-[11px] text-ink-3">暂无图模型（可新建或配置 agent.graph_paths）</p>
            ) : null}
          </div>
        </aside>
        <div className="flex min-w-0 flex-1 flex-col">
          <div className="flex items-center gap-2 border-b border-line px-3 py-2">
            <span className="text-13 text-ink-2">{selected ?? '新建图模型'}</span>
            <button
              type="button"
              onClick={() => void save()}
              disabled={busy || !text.trim()}
              className="ml-auto rounded bg-[#16181d] px-3 py-1 text-12 text-white disabled:opacity-50"
            >
              保存
            </button>
            {selected ? (
              <button
                type="button"
                onClick={() => void remove()}
                disabled={busy}
                className="rounded border border-line px-2 py-1 text-12 text-bad"
              >
                删除
              </button>
            ) : null}
          </div>
          {error ? (
            <div className="border-b border-line bg-surface-2 px-3 py-1.5 text-12 text-bad">{error}</div>
          ) : null}
          <div className="flex items-center gap-1 border-b border-line px-2 py-1 text-[11.5px]">
            <button
              type="button"
              onClick={() => {
                setMode('visual')
                setEditorKey((key) => key + 1)
              }}
              className={`rounded px-2 py-1 ${
                mode === 'visual' ? 'bg-accent/10 text-accent' : 'text-ink-3 hover:text-ink'
              }`}
            >
              可视化
            </button>
            <button
              type="button"
              onClick={() => setMode('json')}
              className={`rounded px-2 py-1 ${
                mode === 'json' ? 'bg-accent/10 text-accent' : 'text-ink-3 hover:text-ink'
              }`}
            >
              JSON
            </button>
          </div>
          {mode === 'visual' ? (
            <GraphEditor key={editorKey} value={text} onChange={setText} />
          ) : (
            <>
              <textarea
                value={text}
                onChange={(event) => setText(event.target.value)}
                placeholder='粘贴图模型 JSON（{"id": "...", "nodes": [...], "edges": [...]}）'
                spellCheck={false}
                className="min-h-0 flex-1 resize-none bg-surface p-3 font-mono text-[12px] text-ink outline-none"
              />
              <GraphPreview text={text} />
            </>
          )}
        </div>
      </div>
    </div>
  )
}

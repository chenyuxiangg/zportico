import { useEffect, useState } from 'react'

import { api } from '../../api/client'
import type { Project, ProjectWorkTokens, WorkTokenSummary } from '../../api/types'
import { Button } from '../../components/Button'

interface ProjectTokensDialogProps {
  project: Project
  onClose: () => void
  onSaved?: () => void
}

/**
 * 项目令牌：项目下所有会话自动继承；已有会话下一轮工具调用生效。
 */
export function ProjectTokensDialog({ project, onClose, onSaved }: ProjectTokensDialogProps) {
  const [bindings, setBindings] = useState<ProjectWorkTokens | null>(null)
  const [tokens, setTokens] = useState<WorkTokenSummary[]>([])
  const [selected, setSelected] = useState<string[]>([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    Promise.all([api.getProjectWorkTokens(project.id), api.listWorkTokens()])
      .then(([b, list]) => {
        if (cancelled) return
        setBindings(b)
        setTokens(list.items)
        setSelected(b.direct.map((item) => item.id))
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '读取项目授权失败')
      })
    return () => {
      cancelled = true
    }
  }, [project.id])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  const save = async () => {
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      await api.putProjectWorkTokens(project.id, selected)
      onSaved?.()
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4" role="dialog" aria-modal="true" aria-label="项目工作令牌">
      <div className="w-full max-w-xl overflow-hidden rounded-xl border border-line bg-surface shadow-xl">
        <div className="flex items-center justify-between border-b border-line px-4 py-3">
          <div>
            <h2 className="text-14 font-semibold text-ink">项目工作令牌 · {project.name}</h2>
            <p className="text-[11px] text-ink-3">项目下所有会话自动继承；解绑会立即撤权。</p>
          </div>
          <button type="button" className="text-ink-3 hover:text-ink" onClick={onClose}>
            关闭
          </button>
        </div>
        <div className="max-h-[60vh] overflow-y-auto p-4">
          {error ? <p className="mb-2 text-[12px] text-bad">{error}</p> : null}
          {bindings?.warnings.length ? (
            <p className="mb-2 text-[11px] text-warn">{bindings.warnings.join('；')}</p>
          ) : null}
          <div className="grid gap-1.5">
            {tokens.length === 0 ? (
              <p className="text-[12px] text-ink-3">还没有工作令牌，可到设置页创建。</p>
            ) : null}
            {tokens.map((token) => (
              <label
                key={token.id}
                className="flex cursor-pointer items-start gap-2 rounded-lg border border-line px-2.5 py-2 hover:bg-surface-2"
              >
                <input
                  type="checkbox"
                  className="mt-0.5"
                  checked={selected.includes(token.id)}
                  onChange={(event) =>
                    setSelected((current) =>
                      event.target.checked
                        ? [...current, token.id]
                        : current.filter((id) => id !== token.id),
                    )
                  }
                />
                <span>
                  <span className="block text-13 font-medium text-ink">{token.name}</span>
                  <span className="block text-[11px] text-ink-3">
                    工具 {token.summary.tools} · 目录 {token.summary.fs} · 仓库 {token.summary.repos}
                  </span>
                </span>
              </label>
            ))}
          </div>
        </div>
        <div className="flex justify-end gap-2 border-t border-line px-4 py-3">
          <Button type="button" variant="ghost" onClick={onClose}>
            取消
          </Button>
          <Button type="button" disabled={busy} onClick={() => void save()}>
            {busy ? '保存中…' : '保存'}
          </Button>
        </div>
      </div>
    </div>
  )
}

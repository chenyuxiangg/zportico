import { useEffect, useState } from 'react'

import { api } from '../../api/client'
import type { Project } from '../../api/types'
import { Button } from '../../components/Button'

interface ProjectAgentsDialogProps {
  project: Project
  onClose: () => void
}

/** 项目根 AGENTS.md 编辑：保存即写盘，提示词每轮重新读取，下一轮对话立即生效。 */
export function ProjectAgentsDialog({ project, onClose }: ProjectAgentsDialogProps) {
  const [text, setText] = useState('')
  const [path, setPath] = useState('')
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    api
      .getProjectInstructions(project.id)
      .then((data) => {
        if (cancelled) return
        setText(data.text)
        setPath(data.path)
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '读取 AGENTS.md 失败')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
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
    if (loading || saving) return
    setSaving(true)
    setError(null)
    setSaved(false)
    try {
      const data = await api.putProjectInstructions(project.id, text)
      setText(data.text)
      setPath(data.path)
      setSaved(true)
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存 AGENTS.md 失败')
    } finally {
      setSaving(false)
    }
  }

  const bytes = new TextEncoder().encode(text).length

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center px-4">
      <button
        type="button"
        aria-label="关闭"
        onClick={onClose}
        className="absolute inset-0 bg-black/30"
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-label={`${project.name} 的 Agent 配置`}
        className="relative flex max-h-[86vh] w-full max-w-[640px] flex-col rounded-[var(--radius-card)] border border-line bg-surface p-5 shadow-pop"
      >
        <h2 className="text-15 font-semibold text-ink">
          项目 Agent 配置
          <span className="ml-2 text-13 font-normal text-ink-3">{project.name}</span>
        </h2>
        <p className="mt-1 break-all text-[11px] text-ink-3">
          {path
            ? `${path} · ${bytes} / ${65536} 字节`
            : '项目根 AGENTS.md · 保存后下一轮对话立即生效'}
        </p>

        <textarea
          autoFocus
          value={text}
          disabled={loading || saving}
          onChange={(event) => {
            setText(event.target.value)
            setSaved(false)
          }}
          spellCheck={false}
          placeholder={'# 项目约定\n\n发布前必须跑：pytest、ruff、tsc、vitest、build……'}
          className="mt-3 min-h-[320px] w-full flex-1 resize-y rounded-md border border-line-strong bg-surface px-2.5 py-2 font-mono text-12 leading-relaxed text-ink focus:outline-none disabled:opacity-60"
        />

        {loading ? <p className="mt-2 text-13 text-ink-3">读取中…</p> : null}
        {error ? <p className="mt-2 text-13 text-bad">{error}</p> : null}
        {saved ? (
          <p className="mt-2 text-13 text-ok">已保存，下一轮对话立即生效。</p>
        ) : (
          <p className="mt-2 text-[11px] text-ink-3">
            这份文件是项目根的 AGENTS.md，注入 agent 提示词；保存后不需要重启或刷新。
          </p>
        )}

        <div className="mt-4 flex items-center justify-end gap-2">
          <Button variant="ghost" size="sm" onClick={onClose}>
            关闭
          </Button>
          <Button variant="primary" size="sm" disabled={loading || saving} onClick={() => void save()}>
            {saving ? '保存中…' : '保存'}
          </Button>
        </div>
      </div>
    </div>
  )
}

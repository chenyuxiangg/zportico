import { useEffect, useState } from 'react'

import { api } from '../../api/client'
import type { Project, WorkspacesResponse } from '../../api/types'
import { Button } from '../../components/Button'

interface ProjectDialogProps {
  workspaces: WorkspacesResponse | undefined
  onClose: () => void
  onCreated: (project: Project) => void
}

/** 新建项目：名称 + 工作区 + 代码仓；后端会把仓库 clone 到工作区。 */
export function ProjectDialog({ workspaces, onClose, onCreated }: ProjectDialogProps) {
  const defaultWorkspace = workspaces?.default ?? workspaces?.items[0]?.path ?? ''
  const [name, setName] = useState('')
  const [workspace, setWorkspace] = useState(defaultWorkspace ? `${defaultWorkspace}/` : '')
  const [repoUrl, setRepoUrl] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  const options = (workspaces?.items ?? []).flatMap((root) => [
    root.path,
    ...root.children.map((child) => child.path),
  ])

  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    if (busy) return
    if (!workspace.trim() || !repoUrl.trim()) {
      setError('工作区和代码仓不能为空')
      return
    }
    setBusy(true)
    setError(null)
    try {
      onCreated(
        await api.createProject({
          name: name.trim() || undefined,
          workspace: workspace.trim(),
          repo_url: repoUrl.trim(),
        }),
      )
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建项目失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center px-4">
      <button
        type="button"
        aria-label="关闭"
        onClick={onClose}
        className="absolute inset-0 bg-black/30"
      />
      <form
        onSubmit={submit}
        className="relative w-full max-w-[460px] rounded-[var(--radius-card)] border border-line bg-surface p-5 shadow-pop"
      >
        <h2 className="text-15 font-semibold text-ink">新建项目</h2>
        <div className="mt-4 flex flex-col gap-3">
          <label className="flex flex-col gap-1 text-[11px] text-ink-3">
            名称
            <input
              autoFocus
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="项目名称"
              className="h-9 rounded-md border border-line-strong bg-surface px-2.5 text-13 text-ink focus:outline-none"
            />
          </label>
          <label className="flex flex-col gap-1 text-[11px] text-ink-3">
            工作区
            <input
              list="project-workspaces"
              value={workspace}
              onChange={(event) => setWorkspace(event.target.value)}
              placeholder="/workspaces/my-project"
              className="h-9 rounded-md border border-line-strong bg-surface px-2.5 font-mono text-13 text-ink focus:outline-none"
            />
            <datalist id="project-workspaces">
              {options.map((path) => (
                <option key={path} value={path} />
              ))}
            </datalist>
          </label>
          <label className="flex flex-col gap-1 text-[11px] text-ink-3">
            代码仓
            <input
              value={repoUrl}
              onChange={(event) => setRepoUrl(event.target.value)}
              placeholder="https://github.com/you/repo.git"
              className="h-9 rounded-md border border-line-strong bg-surface px-2.5 font-mono text-13 text-ink focus:outline-none"
            />
          </label>
        </div>
        {error ? (
          <p role="alert" className="mt-3 text-[11.5px] text-bad">
            {error}
          </p>
        ) : null}
        <div className="mt-4 flex items-center justify-end gap-2">
          <Button type="button" onClick={onClose} disabled={busy}>
            取消
          </Button>
          <Button type="submit" variant="primary" disabled={busy}>
            {busy ? '拉取代码中…' : '创建并拉取'}
          </Button>
        </div>
      </form>
    </div>
  )
}

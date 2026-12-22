import { useEffect, useMemo, useState } from 'react'

import { api } from '../../api/client'
import type {
  WorkTokenDetail,
  WorkTokenOptions,
  WorkTokenSummary,
} from '../../api/types'
import { Button } from '../../components/Button'

const INPUT =
  'w-full rounded-md border border-line-strong bg-surface px-2 py-1 text-13 text-ink placeholder:text-ink-3 focus:outline-none'
const MONO =
  'w-full rounded-md border border-line-strong bg-surface px-2 py-1 font-mono text-[12px] text-ink focus:outline-none'

const DEFAULT_GRANTS = `{
  "version": 1,
  "tools": { "allow": ["read", "glob", "grep"], "deny": [] },
  "fs": [{ "root": "$workspace", "mode": "ro" }],
  "repos": [],
  "network": { "mode": "none" },
  "secrets": [],
  "skills": []
}`

const TEMPLATES: { name: string; grants: string }[] = [
  {
    name: '只读代码审查',
    grants: DEFAULT_GRANTS,
  },
  {
    name: '本地开发',
    grants: `{
  "version": 1,
  "tools": {
    "allow": ["read", "write", "edit", "glob", "grep", "bash", "git_commit", "git_sync", "job_start", "job_list", "job_output", "job_kill"],
    "deny": ["git_push"]
  },
  "fs": [{ "root": "$workspace", "mode": "rw" }],
  "repos": [{ "remote": "github.com/acme/*", "actions": ["read"] }],
  "network": { "mode": "any" },
  "secrets": [],
  "skills": []
}`,
  },
  {
    name: 'GitHub 推送',
    grants: `{
  "version": 1,
  "tools": { "allow": ["read", "write", "edit", "glob", "grep", "git_commit", "git_sync", "git_push"], "deny": ["bash"] },
  "fs": [{ "root": "$workspace", "mode": "rw" }],
  "repos": [{
    "remote": "github.com/acme/widgets",
    "actions": ["read", "push"],
    "branches": ["feat/*", "fix/*"],
    "credential_secret": "github_pat_acme"
  }],
  "network": { "mode": "none" },
  "secrets": [],
  "skills": []
}`,
  },
]

type Draft = {
  id: string | null
  name: string
  description: string
  enabled: boolean
  expiresAt: string
  grants: string
  version: number | null
}

const emptyDraft = (): Draft => ({
  id: null,
  name: '',
  description: '',
  enabled: false,
  expiresAt: '',
  grants: DEFAULT_GRANTS,
  version: null,
})

function draftFrom(token: WorkTokenDetail): Draft {
  return {
    id: token.id,
    name: token.name,
    description: token.description,
    enabled: token.enabled,
    expiresAt: token.expires_at ? token.expires_at.slice(0, 16) : '',
    grants: JSON.stringify(token.grants ?? {}, null, 2),
    version: token.version,
  }
}

function badges(token: WorkTokenSummary): string[] {
  const out = [`工具 ${token.summary.tools}`, `目录 ${token.summary.fs}`]
  if (token.summary.repos > 0) out.push(`仓库 ${token.summary.repos}`)
  if (token.summary.network !== 'none') out.push(`网络 ${token.summary.network}`)
  if (token.summary.secrets > 0) out.push(`凭证 ${token.summary.secrets}`)
  if (token.summary.skills > 0) out.push(`技能 ${token.summary.skills}`)
  return out
}

/**
 * 设置页「工作令牌」：列表 + 编辑器。
 *
 * 授权包结构复杂，表单只做基本信息，grants 用 JSON 编辑并实时校验；保存前
 * 服务端会再按部署上限校验一次。模板只是预填，不锁定字段。
 */
export function WorkTokenSettings() {
  const [items, setItems] = useState<WorkTokenSummary[]>([])
  const [options, setOptions] = useState<WorkTokenOptions | null>(null)
  const [draft, setDraft] = useState<Draft | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const reload = async () => {
    const [list, opts] = await Promise.all([api.listWorkTokens(), api.workTokenOptions()])
    setItems(list.items)
    setOptions(opts)
  }

  useEffect(() => {
    let cancelled = false
    Promise.all([api.listWorkTokens(), api.workTokenOptions()])
      .then(([list, opts]) => {
        if (cancelled) return
        setItems(list.items)
        setOptions(opts)
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '读取工作令牌失败')
      })
    return () => {
      cancelled = true
    }
  }, [])

  const openNew = () => {
    setError(null)
    setNotice(null)
    setDraft(emptyDraft())
  }

  const openEdit = async (id: string) => {
    setError(null)
    setNotice(null)
    try {
      setDraft(draftFrom(await api.getWorkToken(id)))
    } catch (err) {
      setError(err instanceof Error ? err.message : '读取令牌失败')
    }
  }

  const save = async () => {
    if (!draft || busy) return
    let grants: Record<string, unknown>
    try {
      grants = JSON.parse(draft.grants) as Record<string, unknown>
    } catch {
      setError('grants 不是合法 JSON')
      return
    }
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      if (draft.id) {
        await api.updateWorkToken(draft.id, {
          name: draft.name.trim(),
          description: draft.description,
          grants,
          enabled: draft.enabled,
          expires_at: draft.expiresAt ? new Date(draft.expiresAt).toISOString() : null,
          expected_version: draft.version ?? undefined,
        })
      } else {
        await api.createWorkToken({
          name: draft.name.trim(),
          description: draft.description,
          grants,
          enabled: draft.enabled,
          expires_at: draft.expiresAt ? new Date(draft.expiresAt).toISOString() : null,
        })
      }
      setDraft(null)
      setNotice('已保存')
      await reload()
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setBusy(false)
    }
  }

  const toggle = async (token: WorkTokenSummary) => {
    setBusy(true)
    setError(null)
    try {
      if (token.enabled) await api.disableWorkToken(token.id)
      else await api.enableWorkToken(token.id)
      await reload()
    } catch (err) {
      setError(err instanceof Error ? err.message : '操作失败')
    } finally {
      setBusy(false)
    }
  }

  const remove = async (token: WorkTokenSummary) => {
    if (!window.confirm(`物理删除令牌「${token.name}」？绑定会一并解除。`)) return
    setBusy(true)
    setError(null)
    try {
      await api.deleteWorkToken(token.id)
      await reload()
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除失败')
    } finally {
      setBusy(false)
    }
  }

  const duplicate = async (token: WorkTokenSummary) => {
    setBusy(true)
    setError(null)
    try {
      await api.duplicateWorkToken(token.id)
      await reload()
    } catch (err) {
      setError(err instanceof Error ? err.message : '复制失败')
    } finally {
      setBusy(false)
    }
  }

  const limits = useMemo(() => {
    if (!options) return null
    return (
      <div className="rounded-lg border border-line bg-surface-2 px-3 py-2 text-[11px] leading-5 text-ink-3">
        可授权目录：{options.grantable_roots.join('、') || '（未配置）'}
        <br />
        可引用凭证：{options.grantable_secrets.join('、') || '（未配置）'}
        <br />
        仓库 host：{options.allowed_repo_hosts.join('、') || '（未配置）'} · 模式：{options.mode}
      </div>
    )
  }, [options])

  return (
    <section className="flex flex-col gap-3" aria-label="工作令牌">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-15 font-semibold text-ink">工作令牌</h2>
          <p className="mt-0.5 text-[11px] text-ink-3">
            令牌是服务端授权包；绑定到会话或项目后，其工具/目录/仓库/网络/凭证权限对该会话的 agent 生效。
          </p>
        </div>
        <Button type="button" onClick={openNew}>
          新建令牌
        </Button>
      </div>

      {error ? <p className="text-[12px] text-bad">{error}</p> : null}
      {notice ? <p className="text-[12px] text-ok">✓ {notice}</p> : null}
      {limits}

      <div className="overflow-hidden rounded-lg border border-line">
        <table className="w-full text-13">
          <thead className="bg-surface-2 text-left text-[11px] text-ink-3">
            <tr>
              <th className="px-3 py-2">名称</th>
              <th className="px-3 py-2">权限</th>
              <th className="px-3 py-2">绑定</th>
              <th className="px-3 py-2">状态</th>
              <th className="px-3 py-2 text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            {items.length === 0 ? (
              <tr>
                <td className="px-3 py-4 text-ink-3" colSpan={5}>
                  还没有工作令牌。先建一张「只读代码审查」或「本地开发」。
                </td>
              </tr>
            ) : null}
            {items.map((token) => (
              <tr key={token.id} className="border-t border-line align-top">
                <td className="px-3 py-2">
                  <div className="font-medium text-ink">{token.name}</div>
                  <div className="max-w-[280px] truncate text-[11px] text-ink-3">
                    {token.description || token.id}
                  </div>
                </td>
                <td className="px-3 py-2 text-[11px] text-ink-2">{badges(token).join(' · ')}</td>
                <td className="px-3 py-2 text-[11px] text-ink-2">
                  {token.bound.projects} 项目 / {token.bound.sessions} 会话
                </td>
                <td className="px-3 py-2 text-[11px]">
                  <span className={token.enabled ? 'text-ok' : 'text-ink-3'}>
                    {token.enabled ? '启用' : '禁用'}
                  </span>
                  {token.expires_at ? (
                    <div className="text-ink-3">至 {token.expires_at.slice(0, 10)}</div>
                  ) : null}
                </td>
                <td className="px-3 py-2">
                  <div className="flex justify-end gap-1">
                    <button type="button" className="rounded px-1.5 py-1 text-[11px] text-accent hover:bg-surface-2" onClick={() => void openEdit(token.id)}>
                      编辑
                    </button>
                    <button type="button" className="rounded px-1.5 py-1 text-[11px] text-ink-2 hover:bg-surface-2" onClick={() => void duplicate(token)}>
                      复制
                    </button>
                    <button type="button" className="rounded px-1.5 py-1 text-[11px] text-ink-2 hover:bg-surface-2" onClick={() => void toggle(token)}>
                      {token.enabled ? '禁用' : '启用'}
                    </button>
                    <button type="button" className="rounded px-1.5 py-1 text-[11px] text-bad hover:bg-surface-2" onClick={() => void remove(token)}>
                      删除
                    </button>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {draft ? (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4" role="dialog" aria-modal="true" aria-label="编辑工作令牌">
          <div className="flex max-h-[90vh] w-full max-w-3xl flex-col overflow-hidden rounded-xl border border-line bg-surface shadow-xl">
            <div className="flex items-center justify-between border-b border-line px-4 py-3">
              <h3 className="text-14 font-semibold text-ink">{draft.id ? '编辑工作令牌' : '新建工作令牌'}</h3>
              <button type="button" className="text-ink-3 hover:text-ink" onClick={() => setDraft(null)}>
                关闭
              </button>
            </div>
            <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto p-4">
              <div className="grid gap-3 sm:grid-cols-2">
                <label className="flex flex-col gap-1 text-[11px] text-ink-3">
                  名称
                  <input className={INPUT} value={draft.name} onChange={(e) => setDraft({ ...draft, name: e.target.value })} />
                </label>
                <label className="flex flex-col gap-1 text-[11px] text-ink-3">
                  过期时间（可选）
                  <input className={INPUT} type="datetime-local" value={draft.expiresAt} onChange={(e) => setDraft({ ...draft, expiresAt: e.target.value })} />
                </label>
              </div>
              <label className="flex flex-col gap-1 text-[11px] text-ink-3">
                描述
                <input className={INPUT} value={draft.description} onChange={(e) => setDraft({ ...draft, description: e.target.value })} />
              </label>
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-[11px] text-ink-3">模板：</span>
                {TEMPLATES.map((template) => (
                  <button
                    key={template.name}
                    type="button"
                    className="rounded-full border border-line px-2 py-0.5 text-[11px] text-ink-2 hover:bg-surface-2"
                    onClick={() => setDraft({ ...draft, grants: template.grants })}
                  >
                    {template.name}
                  </button>
                ))}
                <label className="ml-auto flex items-center gap-1 text-[11px] text-ink-2">
                  <input type="checkbox" checked={draft.enabled} onChange={(e) => setDraft({ ...draft, enabled: e.target.checked })} />
                  启用
                </label>
              </div>
              <label className="flex flex-col gap-1 text-[11px] text-ink-3">
                grants（JSON，保存前服务端按部署上限校验）
                <textarea
                  className={`${MONO} min-h-[320px]`}
                  spellCheck={false}
                  value={draft.grants}
                  onChange={(e) => setDraft({ ...draft, grants: e.target.value })}
                />
              </label>
            </div>
            <div className="flex items-center justify-end gap-2 border-t border-line px-4 py-3">
              <Button type="button" variant="ghost" onClick={() => setDraft(null)}>
                取消
              </Button>
              <Button type="button" disabled={busy || !draft.name.trim()} onClick={() => void save()}>
                {busy ? '保存中…' : '保存'}
              </Button>
            </div>
          </div>
        </div>
      ) : null}
    </section>
  )
}

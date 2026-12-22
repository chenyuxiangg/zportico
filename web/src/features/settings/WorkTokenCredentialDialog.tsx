import { useEffect, useMemo, useState } from 'react'

import { api } from '../../api/client'
import type { WorkTokenOptions } from '../../api/types'
import { Button } from '../../components/Button'
import { secretAllowed } from './workTokenDraft'

const INPUT =
  'h-8 w-full rounded-[length:var(--radius-control)] border border-line-strong bg-surface px-2 text-13 text-ink placeholder:text-ink-3 focus:outline-none'

export type CredentialPlatform = 'github' | 'gitlab' | 'generic'
export type CredentialKind = 'pat' | 'ssh' | 'api_key'

const PLATFORMS: { id: CredentialPlatform; label: string; hint: string }[] = [
  { id: 'github', label: 'GitHub', hint: 'PAT 走 HTTPS，SSH 私钥走 git@github.com' },
  { id: 'gitlab', label: 'GitLab', hint: '需部署方把 host 加进 allowed_repo_hosts' },
  { id: 'generic', label: '通用 API 密钥', hint: '给工具用（搜索、模型、自建服务）' },
]

const KINDS: Record<CredentialPlatform, { id: CredentialKind; label: string; note: string }[]> = {
  github: [
    { id: 'pat', label: 'Personal Access Token', note: '需要 repo 作用域；值以 ghp_ 开头' },
    { id: 'ssh', label: 'SSH 私钥', note: 'OpenSSH 私钥全文；部署需允许宿主 SSH' },
  ],
  gitlab: [
    { id: 'pat', label: 'Personal Access Token', note: '需要 read_repository / write_repository' },
    { id: 'ssh', label: 'SSH 私钥', note: 'OpenSSH 私钥全文' },
  ],
  generic: [{ id: 'api_key', label: 'API 密钥', note: '工具用；名字由你定，需在部署白名单内' }],
}

const PREFIX: Record<CredentialPlatform, Record<CredentialKind, string>> = {
  github: { pat: 'github_pat_', ssh: 'github_ssh_', api_key: 'github_key_' },
  gitlab: { pat: 'gitlab_pat_', ssh: 'gitlab_ssh_', api_key: 'gitlab_key_' },
  generic: { pat: 'api_key_', ssh: 'api_key_', api_key: 'api_key_' },
}

const platformLabel = (id: string): string =>
  PLATFORMS.find((item) => item.id === id)?.label ?? id

/**
 * 「添加 / 替换凭证」弹窗：按平台 + 认证方式填名字和值。
 *
 * 值只走 `PUT /settings/secrets/{name}`（写 `data/secrets.yaml`，0600），
 * 保存后立刻清空内存里的副本，绝不回显。名字不在部署白名单时给出明确提示：
 * 值仍会落盘，但引用它的令牌会被服务端拒绝，所以要提前说清楚。
 */
export function WorkTokenCredentialDialog({
  options,
  preset,
  onClose,
  onSaved,
}: {
  options: WorkTokenOptions | null
  /** 编辑已有凭证时预填名字（值永远为空，不回显）。 */
  preset?: { name: string; platform: string; kind: string }
  onClose: () => void
  /** 保存成功后回调凭证名，调用方据此把这把凭证引到令牌里。 */
  onSaved: (name: string) => void
}) {
  const [platform, setPlatform] = useState<CredentialPlatform>(
    (preset?.platform as CredentialPlatform) ?? 'github',
  )
  const [kind, setKind] = useState<CredentialKind>((preset?.kind as CredentialKind) ?? 'pat')
  const [name, setName] = useState(preset?.name ?? PREFIX.github.pat)
  const [value, setValue] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const kinds = KINDS[platform]
  const allowed = useMemo(
    () => (options ? secretAllowed(name, options.grantable_secrets) : true),
    [name, options],
  )

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  const pickPlatform = (next: CredentialPlatform) => {
    setPlatform(next)
    const nextKind = KINDS[next][0].id
    setKind(nextKind)
    // 名字跟着平台/方式改前缀，但用户改过就尊重用户（以旧前缀开头才替换）。
    setName((prev) => {
      const oldPrefixes = Object.values(PREFIX).flatMap((item) => Object.values(item))
      const hit = oldPrefixes.find((prefix) => prev.startsWith(prefix))
      return hit ? PREFIX[next][nextKind] + prev.slice(hit.length) : prev
    })
  }

  const pickKind = (next: CredentialKind) => {
    setKind(next)
    setName((prev) => {
      const oldPrefix = PREFIX[platform][kind]
      return prev.startsWith(oldPrefix)
        ? PREFIX[platform][next] + prev.slice(oldPrefix.length)
        : prev
    })
  }

  const save = async () => {
    if (busy) return
    const trimmedName = name.trim()
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(trimmedName)) {
      setError('凭证名只能由字母、数字、下划线组成，且不能以数字开头')
      return
    }
    if (!value.trim()) {
      setError('凭证值不能为空')
      return
    }
    setBusy(true)
    setError(null)
    try {
      await api.putSecret(trimmedName, value.trim())
      // 立刻清掉明文，别留在组件的 state 里。
      setValue('')
      onSaved(trimmedName)
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存凭证失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div
      className="fixed inset-0 z-[60] flex items-center justify-center bg-black/30 p-4"
      role="dialog"
      aria-modal="true"
      aria-label="添加凭证"
    >
      <div className="flex max-h-[90vh] w-full max-w-lg flex-col overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface shadow-[var(--shadow-pop)]">
        <div className="flex items-center justify-between border-b border-line px-4 py-3">
          <h3 className="text-15 font-semibold text-ink">
            {preset ? '替换凭证值' : '添加凭证'}
          </h3>
          <button type="button" className="text-13 text-ink-3 hover:text-ink" onClick={onClose}>
            关闭
          </button>
        </div>

        <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto p-4">
          <div className="flex flex-col gap-1.5">
            <span className="text-13 text-ink-2">平台</span>
            <div className="flex flex-wrap gap-1.5">
              {PLATFORMS.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  aria-pressed={platform === item.id}
                  className={`rounded-full border px-3 py-1 text-13 ${
                    platform === item.id
                      ? 'border-accent bg-accent-soft text-ink'
                      : 'border-line text-ink-2 hover:bg-surface-2'
                  }`}
                  onClick={() => pickPlatform(item.id)}
                >
                  {item.label}
                </button>
              ))}
            </div>
            <p className="text-13 text-ink-3">
              {PLATFORMS.find((item) => item.id === platform)?.hint}
            </p>
          </div>

          <div className="flex flex-col gap-1.5">
            <span className="text-13 text-ink-2">认证方式</span>
            <div className="grid gap-2 sm:grid-cols-2">
              {kinds.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  aria-pressed={kind === item.id}
                  className={`flex flex-col items-start gap-0.5 rounded-[length:var(--radius-control)] border px-3 py-2 text-left ${
                    kind === item.id
                      ? 'border-accent bg-accent-soft'
                      : 'border-line hover:bg-surface-2'
                  }`}
                  onClick={() => pickKind(item.id)}
                >
                  <span className="text-13 font-medium text-ink">{item.label}</span>
                  <span className="text-13 text-ink-3">{item.note}</span>
                </button>
              ))}
            </div>
          </div>

          <label className="flex flex-col gap-1 text-13 text-ink-2">
            凭证名
            <input
              className={`${INPUT} font-mono`}
              value={name}
              spellCheck={false}
              onChange={(event) => setName(event.target.value)}
            />
            <span className="text-13 text-ink-3">
              令牌里只保存这个名字，值不会进 grants。
            </span>
          </label>

          <label className="flex flex-col gap-1 text-13 text-ink-2">
            {kind === 'ssh' ? 'SSH 私钥内容' : '密钥值'}
            <textarea
              className="min-h-[96px] w-full rounded-[length:var(--radius-control)] border border-line-strong bg-surface px-2 py-1.5 font-mono text-13 text-ink placeholder:text-ink-3 focus:outline-none"
              spellCheck={false}
              autoComplete="off"
              placeholder={kind === 'ssh' ? '-----BEGIN OPENSSH PRIVATE KEY-----' : '粘贴密钥'}
              value={value}
              onChange={(event) => setValue(event.target.value)}
            />
            <span className="text-13 text-ink-3">
              写入 data/secrets.yaml（0600）；保存后不再回显，换值请重新粘贴。
            </span>
          </label>

          {!allowed ? (
            <p className="text-13 text-warn">
              该名字不在部署白名单（{options?.grantable_secrets.join('、') || '（空）'}）。
              值仍会保存，但引用它的令牌会被服务端拒绝；请让部署方用通配前缀（如
              <span className="font-mono"> github_pat_*</span>）放行。
            </p>
          ) : null}
          {error ? <p className="text-13 text-bad">{error}</p> : null}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-line px-4 py-3">
          <Button type="button" variant="ghost" onClick={onClose}>
            取消
          </Button>
          <Button
            type="button"
            variant="primary"
            disabled={busy || !name.trim() || !value.trim()}
            onClick={() => void save()}
          >
            {busy ? '保存中…' : preset ? '替换并引用' : '保存并引用'}
          </Button>
        </div>
      </div>
    </div>
  )
}

export { platformLabel }

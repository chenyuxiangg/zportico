import { useEffect, useMemo, useState } from 'react'

import { api } from '../../api/client'
import type { SessionAccessPayload, SessionWorkTokens, WorkTokenSummary } from '../../api/types'
import { Button } from '../../components/Button'

interface SessionAuthzDialogProps {
  sessionId: string
  onClose: () => void
}

function TokenRow({
  token,
  checked,
  disabled,
  onToggle,
}: {
  token: WorkTokenSummary
  checked: boolean
  disabled?: boolean
  onToggle?: (checked: boolean) => void
}) {
  return (
    <label className={`flex items-start gap-2 rounded-lg border border-line px-2.5 py-2 ${disabled ? 'opacity-70' : 'cursor-pointer hover:bg-surface-2'}`}>
      <input
        type="checkbox"
        className="mt-0.5"
        checked={checked}
        disabled={disabled}
        onChange={(event) => onToggle?.(event.target.checked)}
      />
      <span className="min-w-0">
        <span className="block text-13 font-medium text-ink">{token.name}</span>
        <span className="block text-[11px] text-ink-3">
          工具 {token.summary.tools} · 目录 {token.summary.fs} · 仓库 {token.summary.repos} · 网络 {token.summary.network}
        </span>
      </span>
    </label>
  )
}

/**
 * 会话授权面板：直接绑定 / 项目继承 / 生效权限。
 * 修改立即生效（下一轮工具调用），解绑会立即撤权。
 */
export function SessionAuthzDialog({ sessionId, onClose }: SessionAuthzDialogProps) {
  const [bindings, setBindings] = useState<SessionWorkTokens | null>(null)
  const [access, setAccess] = useState<SessionAccessPayload | null>(null)
  const [tokens, setTokens] = useState<WorkTokenSummary[]>([])
  const [selected, setSelected] = useState<string[]>([])
  const [inherit, setInherit] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const load = async () => {
    const [b, a, list] = await Promise.all([
      api.getSessionWorkTokens(sessionId),
      api.getSessionAccess(sessionId),
      api.listWorkTokens(),
    ])
    setBindings(b)
    setAccess(a)
    setTokens(list.items)
    setSelected(b.direct.map((item) => item.id))
    setInherit(b.inherit_project)
  }

  useEffect(() => {
    let cancelled = false
    Promise.all([
      api.getSessionWorkTokens(sessionId),
      api.getSessionAccess(sessionId),
      api.listWorkTokens(),
    ])
      .then(([b, a, list]) => {
        if (cancelled) return
        setBindings(b)
        setAccess(a)
        setTokens(list.items)
        setSelected(b.direct.map((item) => item.id))
        setInherit(b.inherit_project)
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '读取授权失败')
      })
    return () => {
      cancelled = true
    }
  }, [sessionId])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  const effectiveNames = useMemo(
    () => new Set((bindings?.effective ?? []).map((item) => item.id)),
    [bindings],
  )

  const save = async () => {
    if (busy) return
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      await api.putSessionWorkTokens(sessionId, selected, inherit)
      await load()
      setNotice('已保存，下一轮工具调用生效')
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4" role="dialog" aria-modal="true" aria-label="会话授权">
      <div className="flex max-h-[88vh] w-full max-w-2xl flex-col overflow-hidden rounded-xl border border-line bg-surface shadow-xl">
        <div className="flex items-center justify-between border-b border-line px-4 py-3">
          <div>
            <h2 className="text-14 font-semibold text-ink">会话授权</h2>
            <p className="text-[11px] text-ink-3">令牌绑定到会话；项目令牌按项目实时继承。</p>
          </div>
          <button type="button" className="text-ink-3 hover:text-ink" onClick={onClose}>
            关闭
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto p-4">
          {error ? <p className="mb-2 text-[12px] text-bad">{error}</p> : null}
          {notice ? <p className="mb-2 text-[12px] text-ok">✓ {notice}</p> : null}
          {access?.warnings.length ? (
            <ul className="mb-3 rounded-lg border border-warn/30 bg-warn/10 px-3 py-2 text-[11px] text-warn">
              {access.warnings.map((warning) => (
                <li key={warning}>{warning}</li>
              ))}
            </ul>
          ) : null}

          <h3 className="mb-1.5 text-[12px] font-semibold text-ink-2">直接授权</h3>
          <div className="mb-3 grid gap-1.5">
            {tokens.length === 0 ? (
              <p className="text-[12px] text-ink-3">还没有工作令牌，可到设置页创建。</p>
            ) : null}
            {tokens.map((token) => (
              <TokenRow
                key={token.id}
                token={token}
                checked={selected.includes(token.id)}
                onToggle={(checked) =>
                  setSelected((current) =>
                    checked ? [...current, token.id] : current.filter((id) => id !== token.id),
                  )
                }
              />
            ))}
          </div>

          <label className="mb-3 flex items-center gap-2 text-[12px] text-ink-2">
            <input type="checkbox" checked={inherit} onChange={(event) => setInherit(event.target.checked)} />
            继承项目绑定
            {bindings && bindings.inherited.length > 0 ? (
              <span className="text-[11px] text-ink-3">（{bindings.inherited.map((item) => item.name).join('、')}）</span>
            ) : null}
          </label>

          <h3 className="mb-1.5 text-[12px] font-semibold text-ink-2">生效权限</h3>
          <div className="rounded-lg border border-line bg-surface-2 p-3 text-[11px] leading-5 text-ink-2">
            <div>模式：{access?.mode ?? '…'}</div>
            <div>令牌：{(bindings?.effective ?? []).map((item) => item.name).join('、') || '无'}</div>
            <div>工具：{access?.effective.tools.join('、') || '无'}</div>
            <div>
              网络：
              {access?.effective.network.mode === 'none'
                ? '关闭'
                : `${access?.effective.network.mode} ${access?.effective.network.hosts.join(' ') ?? ''}`}
            </div>
            <div>凭证：{access?.effective.secrets.join('、') || '无'}</div>
            {effectiveNames.size > 0 ? (
              <div className="text-ink-3">有效令牌 {effectiveNames.size} 张</div>
            ) : null}
          </div>
        </div>
        <div className="flex items-center justify-end gap-2 border-t border-line px-4 py-3">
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

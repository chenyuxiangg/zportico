import { useState } from 'react'

import { api } from '../../api/client'
import type { AuthStatus } from '../../api/types'
import { Button } from '../../components/Button'

/** 登录页：只有密码（单用户），提交后由 App 切换到主界面。 */
export function LoginPage({ onSuccess }: { onSuccess: (status: AuthStatus) => void }) {
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!password || busy) return
    setBusy(true)
    setError(null)
    try {
      onSuccess(await api.login(password))
    } catch (err) {
      setError(err instanceof Error ? err.message : '登录失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-app px-4">
      <form
        onSubmit={submit}
        className="w-full max-w-[360px] rounded-[var(--radius-card)] border border-line bg-surface p-6 shadow-card"
      >
        <div className="mb-6 flex items-center gap-2">
          <span className="flex h-7 w-7 items-center justify-center rounded-[7px] bg-accent font-brand text-[12px] font-semibold text-white">
            Z
          </span>
          <span className="font-brand text-15 font-semibold tracking-tight text-ink">ZPortico</span>
        </div>
        <label className="flex flex-col gap-1 text-[11px] text-ink-3">
          密码
          <input
            type="password"
            autoFocus
            autoComplete="current-password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            className="h-9 w-full rounded-md border border-line-strong bg-surface px-2.5 text-13 text-ink focus:outline-none"
          />
        </label>
        {error ? (
          <p role="alert" className="mt-2 text-[11.5px] text-bad">
            {error}
          </p>
        ) : null}
        <Button
          type="submit"
          variant="primary"
          className="mt-4 w-full"
          disabled={busy || !password}
        >
          {busy ? '登录中…' : '登录'}
        </Button>
      </form>
    </div>
  )
}

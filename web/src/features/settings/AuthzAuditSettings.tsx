import { useEffect, useState } from 'react'

import { api } from '../../api/client'
import type { AuthzAuditItem } from '../../api/types'
import { Button } from '../../components/Button'

const INPUT =
  'w-full rounded-md border border-line-strong bg-surface px-2 py-1 text-13 text-ink placeholder:text-ink-3 focus:outline-none'

/** 授权审计：只看判定元数据，不显示密钥值。 */
export function AuthzAuditSettings() {
  const [items, setItems] = useState<AuthzAuditItem[]>([])
  const [sessionId, setSessionId] = useState('')
  const [decision, setDecision] = useState<'' | 'allow' | 'deny'>('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = async () => {
    setBusy(true)
    setError(null)
    try {
      const result = await api.listAuthzAudit({
        sessionId: sessionId.trim() || undefined,
        decision: decision || undefined,
        limit: 200,
      })
      setItems(result.items)
    } catch (err) {
      setError(err instanceof Error ? err.message : '读取审计失败')
    } finally {
      setBusy(false)
    }
  }

  useEffect(() => {
    void load()
    // 首次进入加载最近 200 条；筛选靠手动刷新。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  return (
    <section className="flex flex-col gap-3" aria-label="授权审计">
      <div>
        <h2 className="text-15 font-semibold text-ink">授权审计</h2>
        <p className="mt-0.5 text-[11px] text-ink-3">
          记录工作令牌的绑定与工具/路径/仓库/网络拒绝；只显示资源与凭证名，不显示凭证值。
        </p>
      </div>
      <div className="flex flex-wrap items-end gap-2">
        <label className="flex min-w-[220px] flex-1 flex-col gap-1 text-[11px] text-ink-3">
          会话 id（可选）
          <input
            className={INPUT}
            value={sessionId}
            placeholder="sess_..."
            onChange={(event) => setSessionId(event.target.value)}
          />
        </label>
        <label className="flex flex-col gap-1 text-[11px] text-ink-3">
          判定
          <select
            className={INPUT}
            value={decision}
            onChange={(event) => setDecision(event.target.value as '' | 'allow' | 'deny')}
          >
            <option value="">全部</option>
            <option value="deny">拒绝</option>
            <option value="allow">允许</option>
          </select>
        </label>
        <Button type="button" disabled={busy} onClick={() => void load()}>
          {busy ? '查询中…' : '查询'}
        </Button>
      </div>
      {error ? <p className="text-[12px] text-bad">{error}</p> : null}
      <div className="overflow-x-auto rounded-lg border border-line">
        <table className="w-full min-w-[680px] text-13">
          <thead className="bg-surface-2 text-left text-[11px] text-ink-3">
            <tr>
              <th className="px-3 py-2">时间</th>
              <th className="px-3 py-2">会话</th>
              <th className="px-3 py-2">资源</th>
              <th className="px-3 py-2">动作</th>
              <th className="px-3 py-2">判定</th>
              <th className="px-3 py-2">原因</th>
            </tr>
          </thead>
          <tbody>
            {items.length === 0 ? (
              <tr>
                <td className="px-3 py-4 text-ink-3" colSpan={6}>
                  还没有审计记录。
                </td>
              </tr>
            ) : null}
            {items.map((item) => (
              <tr key={item.id} className="border-t border-line align-top">
                <td className="whitespace-nowrap px-3 py-2 text-[11px] text-ink-3">
                  {item.at.slice(0, 19).replace('T', ' ')}
                </td>
                <td className="px-3 py-2 font-mono text-[11px] text-ink-2">{item.session_id || '—'}</td>
                <td className="px-3 py-2 text-[11px] text-ink-2">
                  <span className="text-ink-3">{item.resource_type}: </span>
                  {item.resource}
                </td>
                <td className="px-3 py-2 text-[11px]">{item.action}</td>
                <td className="px-3 py-2 text-[11px]">
                  <span className={item.decision === 'deny' ? 'text-bad' : 'text-ok'}>
                    {item.decision === 'deny' ? '拒绝' : '允许'}
                  </span>
                </td>
                <td className="max-w-[260px] px-3 py-2 text-[11px] text-ink-3">{item.reason}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}

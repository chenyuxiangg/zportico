/**
 * 会话级请求覆盖面板：这一会话的每一轮都用指定的部署与凭证。
 *
 * 只收集草稿与校验；真正的生效在网关（`overrides`），凭证只接受 `${secret:NAME}` 引用。
 */

import { useMemo } from 'react'

import type { CatalogResponse } from '../../api/types'
import { Button } from '../../components/Button'
import { MAX_TIMEOUT_S, type OverrideDraft, emptyDraft } from './sessionOverrides'

const INPUT =
  'w-full rounded-md border border-slate-300 px-2 py-1 text-sm text-slate-800 focus:border-portico-500 focus:outline-none'

interface FieldProps {
  label: string
  hint?: string
  children: React.ReactNode
}

function Field({ label, hint, children }: FieldProps) {
  return (
    <label className="flex flex-col gap-1 text-xs text-slate-500">
      {label}
      {children}
      {hint ? <span className="text-[11px] text-slate-400">{hint}</span> : null}
    </label>
  )
}

interface Props {
  draft: OverrideDraft
  onChange: (draft: OverrideDraft) => void
  onApply: () => void
  onClear: () => void
  onClose: () => void
  error: string | null
  catalog: CatalogResponse | undefined
  secretNames: string[]
  active: boolean
}

export function SessionOverridePanel({
  draft,
  onChange,
  onApply,
  onClear,
  onClose,
  error,
  catalog,
  secretNames,
  active,
}: Props) {
  const vendors = useMemo(() => (catalog?.vendors ?? []).filter((v) => v.available), [catalog])
  const models = useMemo(() => {
    const vendor = vendors.find((item) => item.provider === draft.provider.trim())
    return (vendor?.models ?? []).map((model) => model.id)
  }, [vendors, draft.provider])

  const patch = (part: Partial<OverrideDraft>) => onChange({ ...draft, ...part })

  return (
    <section
      aria-label="本会话的请求覆盖"
      className="flex flex-col gap-3 border-b border-slate-200 bg-slate-50 px-4 py-3"
    >
      <div className="flex items-center gap-2">
        <h2 className="text-sm font-semibold text-slate-700">本会话的请求覆盖</h2>
        <span className="text-xs text-slate-400">
          {active ? '已生效：每一轮都带上' : '未生效：保存后才对本会话生效'}
        </span>
        <Button variant="ghost" className="ml-auto" onClick={onClose}>
          收起
        </Button>
      </div>

      <p className="text-xs text-slate-500">
        覆盖只在这个会话里生效，不改网关配置。凭证只写 <code>{'${secret:NAME}'}</code> 引用，
        明文会被网关拒绝；带覆盖的请求只接受本机界面发起。
      </p>

      {error ? (
        <div role="alert" className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">
          {error}
        </div>
      ) : null}

      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4">
        <Field label="厂商（provider）" hint="留空则用网关配置的别名">
          <input
            className={INPUT}
            list="override-vendors"
            value={draft.provider}
            placeholder="zhipu"
            onChange={(event) => patch({ provider: event.target.value })}
          />
        </Field>
        <Field label="型号（model）" hint="与厂商成对出现">
          <input
            className={INPUT}
            list="override-models"
            value={draft.model}
            placeholder="glm-4.7"
            onChange={(event) => patch({ model: event.target.value })}
          />
        </Field>
        <Field label="base_url（可空）" hint="留空用网关厂商表的端点">
          <input
            className={INPUT}
            value={draft.base_url}
            placeholder="https://open.bigmodel.cn/api/paas/v4"
            onChange={(event) => patch({ base_url: event.target.value })}
          />
        </Field>
        <Field label="凭证（可空）" hint="留空用网关厂商表的密钥">
          <input
            className={INPUT}
            list="override-secrets"
            value={draft.credential}
            placeholder="${secret:ZHIPUAI_API_KEY}"
            onChange={(event) => patch({ credential: event.target.value })}
          />
        </Field>
        <Field label="超时（秒，可空）" hint={`0–${MAX_TIMEOUT_S}，留空用适配器默认值`}>
          <input
            className={INPUT}
            type="number"
            min={1}
            max={MAX_TIMEOUT_S}
            value={draft.timeout}
            onChange={(event) => patch({ timeout: event.target.value })}
          />
        </Field>
        <div className="sm:col-span-2 lg:col-span-3">
          <Field label="透传字段（JSON，可空）" hint='例如 {"enable_thinking": true}'>
            <input
              className={INPUT}
              value={draft.vendor}
              onChange={(event) => patch({ vendor: event.target.value })}
            />
          </Field>
        </div>
      </div>

      <datalist id="override-vendors">
        {vendors.map((vendor) => (
          <option key={vendor.provider} value={vendor.provider}>
            {vendor.name}
          </option>
        ))}
      </datalist>
      <datalist id="override-models">
        {models.map((id) => (
          <option key={id} value={id} />
        ))}
      </datalist>
      <datalist id="override-secrets">
        {secretNames.map((name) => (
          <option key={name} value={`\${secret:${name}}`} />
        ))}
      </datalist>

      <div className="flex gap-2">
        <Button variant="primary" onClick={onApply}>
          对本会话生效
        </Button>
        <Button onClick={() => onChange(emptyDraft())}>清空表单</Button>
        <Button variant="danger" onClick={onClear}>
          关掉覆盖
        </Button>
      </div>
    </section>
  )
}

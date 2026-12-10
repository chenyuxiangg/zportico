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
  'w-full rounded-md border border-line-strong px-2 py-1 text-sm text-ink focus:border-portico-500 focus:outline-none'

interface FieldProps {
  label: string
  children: React.ReactNode
}

function Field({ label, children }: FieldProps) {
  return (
    <label className="flex flex-col gap-1 text-13 text-ink-2">
      {label}
      {children}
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
      className="flex flex-col gap-3 border-b border-line bg-surface-2 px-4 py-3"
    >
      <div className="flex items-center gap-2">
        <h2 className="text-sm font-semibold text-ink">请求覆盖</h2>
        <Button variant="ghost" className="ml-auto" onClick={onClose}>
          收起
        </Button>
      </div>

      {error ? (
        <div role="alert" className="rounded-lg border border-line bg-surface-2 px-3 py-2 text-sm text-bad">
          {error}
        </div>
      ) : null}

      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4">
        <Field label="厂商（provider）">
          <input
            className={INPUT}
            list="override-vendors"
            value={draft.provider}
            placeholder="zhipu"
            onChange={(event) => patch({ provider: event.target.value })}
          />
        </Field>
        <Field label="型号（model）">
          <input
            className={INPUT}
            list="override-models"
            value={draft.model}
            placeholder="glm-4.7"
            onChange={(event) => patch({ model: event.target.value })}
          />
        </Field>
        <Field label="base_url（可空）">
          <input
            className={INPUT}
            value={draft.base_url}
            placeholder="https://open.bigmodel.cn/api/paas/v4"
            onChange={(event) => patch({ base_url: event.target.value })}
          />
        </Field>
        <Field label="凭证（可空）">
          <input
            className={INPUT}
            list="override-secrets"
            value={draft.credential}
            placeholder="${secret:ZHIPUAI_API_KEY}"
            onChange={(event) => patch({ credential: event.target.value })}
          />
        </Field>
        <Field label="超时（秒，可空）">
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
          <Field label="透传字段（JSON，可空）">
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

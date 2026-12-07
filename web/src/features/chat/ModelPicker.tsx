import { useMemo } from 'react'

import { defaultAlias, modelAliases } from '../../api/client'
import type { ModelsResponse } from '../../api/types'

interface ModelPickerProps {
  models: ModelsResponse | undefined
  value: string | null
  onChange: (model: string) => void
}

/** 顶栏的模型选择器：别名来自 GET /api/v1/models。 */
export function ModelPicker({ models, value, onChange }: ModelPickerProps) {
  const options = useMemo(() => {
    const aliases = modelAliases(models)
    const fallback = defaultAlias(models)
    return aliases.map((alias) => {
      const deployment = models?.aliases?.[alias]?.[0]
      const label = deployment
        ? `${alias}（${deployment.provider} / ${deployment.model}）`
        : alias
      return { alias, label, fallback: alias === fallback }
    })
  }, [models])

  return (
    <label className="flex items-center gap-2 text-sm text-slate-600">
      <span className="sr-only">选择模型</span>
      <select
        aria-label="选择模型"
        className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-800 shadow-sm hover:border-slate-400"
        value={value ?? ''}
        onChange={(event) => onChange(event.target.value)}
      >
        <option value="">默认模型</option>
        {options.map((option) => (
          <option key={option.alias} value={option.alias}>
            {option.label}
            {option.fallback ? '（默认）' : ''}
          </option>
        ))}
      </select>
    </label>
  )
}

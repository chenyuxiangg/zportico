import { useMemo } from 'react'

import { defaultAlias } from '../../api/client'
import type { ModelsResponse } from '../../api/types'
import { buildModelGroups } from './modelOptions'

interface ModelPickerProps {
  models: ModelsResponse | undefined
  value: string | null
  onChange: (model: string) => void
}

/**
 * 顶栏的模型选择器：数据来自 GET /api/v1/models。
 *
 * 按别名分组，把注册表里的每一个部署都列出来供直接选择；选项值是
 * provider/model，后端注册表能精确命中该部署。第一项是默认别名本身，
 * 表示交给路由按 priority 自动选。
 */
export function ModelPicker({ models, value, onChange }: ModelPickerProps) {
  const groups = useMemo(() => buildModelGroups(models), [models])
  const fallback = defaultAlias(models)

  return (
    <label className="flex items-center gap-2 text-sm text-slate-600">
      <span className="sr-only">选择模型</span>
      <select
        aria-label="选择模型"
        className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-800 shadow-sm hover:border-slate-400"
        value={value ?? ''}
        onChange={(event) => onChange(event.target.value)}
      >
        <option value={fallback ?? ''}>
          {fallback ? `默认别名 · ${fallback}（按优先级自动选）` : '默认模型'}
        </option>
        {groups.map((group) => (
          <optgroup key={group.alias} label={group.alias}>
            {group.options.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
                {option.preferred ? '（首选）' : ''}
              </option>
            ))}
          </optgroup>
        ))}
      </select>
    </label>
  )
}

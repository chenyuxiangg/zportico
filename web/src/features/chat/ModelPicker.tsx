import { useMemo } from 'react'

import { defaultAlias } from '../../api/client'
import type { CatalogResponse, ModelsResponse } from '../../api/types'
import { buildModelGroups } from './modelGroups'

interface ModelPickerProps {
  models: ModelsResponse | undefined
  catalog: CatalogResponse | undefined
  value: string | null
  onChange: (model: string) => void
}

/**
 * 顶栏的模型选择器。
 *
 * 第一组是模型注册表里的别名（按优先级自动选），后面每个厂商一组，
 * 组内是网关动态发现的型号，带功能分类与免费标记；选项值是 provider/model，
 * 后端注册表能精确命中该部署。
 */
export function ModelPicker({ models, catalog, value, onChange }: ModelPickerProps) {
  const groups = useMemo(() => buildModelGroups(models, catalog), [models, catalog])
  const fallback = defaultAlias(models)

  return (
    <label className="flex items-center gap-2 text-13 text-ink-2">
      <span className="sr-only">选择模型</span>
      <select
        aria-label="选择模型"
        className="h-7 rounded-[7px] border border-line-strong bg-surface px-2 text-13 text-ink hover:border-ink-3"
        value={value ?? ''}
        onChange={(event) => onChange(event.target.value)}
      >
        <option value={fallback ?? ''}>
          {fallback ? `默认别名 · ${fallback}（按优先级自动选）` : '默认模型'}
        </option>
        {groups.map((group) => (
          <optgroup key={group.group} label={group.group}>
            {group.choices.map((choice) => (
              <option key={choice.value} value={choice.value}>
                {choice.label}
              </option>
            ))}
          </optgroup>
        ))}
      </select>
    </label>
  )
}

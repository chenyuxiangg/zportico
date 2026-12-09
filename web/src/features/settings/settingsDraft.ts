/**
 * 设置页的草稿转换。
 *
 * 界面上的厂商表单把 `extra_models` 当成一行逗号分隔的文本来编辑，
 * 提交前再转回数组；空行（没填 provider / model）直接丢掉，别让写入器去报错。
 */

import type { DeploymentSetting, SettingsSnapshot, VendorSetting } from '../../api/types'

/** 界面里的厂商草稿。 */
export interface VendorDraft {
  provider: string
  name: string
  base_url: string
  models_url: string
  key: string
  /** 逗号分隔的补充型号。 */
  extra_models: string
  note: string
}

export function toVendorDraft(vendor: VendorSetting): VendorDraft {
  return {
    provider: vendor.provider ?? '',
    name: vendor.name ?? '',
    base_url: vendor.base_url ?? '',
    models_url: vendor.models_url ?? '',
    key: vendor.key ?? '',
    extra_models: (vendor.extra_models ?? []).join(', '),
    note: vendor.note ?? '',
  }
}

export function emptyVendorDraft(): VendorDraft {
  return {
    provider: '',
    name: '',
    base_url: '',
    models_url: '',
    key: '',
    extra_models: '',
    note: '',
  }
}

/** 「a, b ,c」→ ['a', 'b', 'c']；空串 → []。 */
export function parseList(text: string): string[] {
  return text
    .split(/[,\n]/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0)
}

export function fromVendorDraft(draft: VendorDraft): VendorSetting {
  return {
    provider: draft.provider.trim(),
    name: draft.name.trim(),
    base_url: draft.base_url.trim(),
    models_url: draft.models_url.trim(),
    key: draft.key.trim(),
    extra_models: parseList(draft.extra_models),
    note: draft.note.trim(),
  }
}

/** 草稿 → 提交给网关的厂商表：没填 provider 的行丢掉。 */
export function vendorsPayload(drafts: VendorDraft[]): VendorSetting[] {
  return drafts.map(fromVendorDraft).filter((vendor) => vendor.provider.length > 0)
}

/** 优先级的合法范围（与内核写入器一致）。 */
export const PRIORITY_MIN = 0
export const PRIORITY_MAX = 1_000_000

/** 优先级兜底：清空、非数字、缺失都算没填。空串要单独判——`Number('')` 是 0。 */
function normalizePriority(value: unknown): number {
  if (value === null || value === undefined) return 100
  const text = typeof value === 'string' ? value.trim() : value
  if (text === '') return 100
  const parsed = Number(text)
  return Number.isFinite(parsed) ? parsed : 100
}

/** 找出第一个越界的 priority；没问题返回 null。提交前先问一句，别让写入器去报错。 */
export function findPriorityProblem(models: Record<string, DeploymentSetting[]>): string | null {
  for (const [alias, deployments] of Object.entries(models)) {
    for (const deployment of deployments) {
      const provider = (deployment.provider ?? '').trim()
      const model = (deployment.model ?? '').trim()
      if (!provider || !model) continue // 空行提交前会被丢掉，不算问题
      const priority = normalizePriority(deployment.priority)
      if (priority < PRIORITY_MIN || priority > PRIORITY_MAX) {
        return `别名 ${alias} 的 ${provider}/${model} 的 priority 是 ${priority}，要在 ${PRIORITY_MIN}–${PRIORITY_MAX} 之间`
      }
    }
  }
  return null
}

/** 草稿 → 提交给网关的别名表：没填 provider 或 model 的部署丢掉，priority 兜底。 */
export function modelsPayload(
  models: Record<string, DeploymentSetting[]>,
): Record<string, DeploymentSetting[]> {
  const out: Record<string, DeploymentSetting[]> = {}
  for (const [alias, deployments] of Object.entries(models)) {
    const name = alias.trim()
    if (!name) continue
    const cleaned = deployments
      .map((deployment) => ({
        ...deployment,
        provider: (deployment.provider ?? '').trim(),
        model: (deployment.model ?? '').trim(),
        priority: normalizePriority(deployment.priority),
      }))
      .filter((deployment) => deployment.provider.length > 0 && deployment.model.length > 0)
    if (cleaned.length > 0) out[name] = cleaned
  }
  return out
}

/** 别名列表（给「默认别名」下拉用），按字母序。 */
export function aliasNames(models: Record<string, DeploymentSetting[]>): string[] {
  return Object.keys(models).sort()
}

/** 快照 → 草稿：厂商与别名各一份。 */
export function draftsFromSnapshot(snapshot: SettingsSnapshot): {
  vendors: VendorDraft[]
  models: Record<string, DeploymentSetting[]>
  defaultAlias: string
} {
  return {
    vendors: (snapshot.vendors ?? []).map(toVendorDraft),
    models: snapshot.models ?? {},
    defaultAlias: snapshot.routing?.default ?? '',
  }
}

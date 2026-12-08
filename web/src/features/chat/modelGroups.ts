import type { CatalogModel, CatalogResponse, CatalogVendor, ModelsResponse } from '../../api/types'

/** 一个可选模型的展示项。 */
export interface ModelChoice {
  /** 传给后端的 model 值 */
  value: string
  /** 界面显示的文本 */
  label: string
  /** 分组名（别名或厂商名） */
  group: string
}

/** 一组模型。 */
export interface ModelGroup {
  group: string
  choices: ModelChoice[]
}

/** 功能分类的展示顺序：先对话模型，再是其它。 */
const CATEGORY_ORDER = [
  'text',
  'multimodal',
  'embedding',
  'image',
  'video',
  'audio',
  'rerank',
  'other',
]

/** 型号的标签：厂商在售 / 仅 LiteLLM 已知 / 手动补充。 */
function sourceLabel(model: CatalogModel): string {
  if (model.sources.includes('api')) return ''
  if (model.sources.includes('extra')) return ' · 存量'
  return ' · 仅已知'
}

/** 单个型号的展示文本。 */
export function modelLabel(model: CatalogModel): string {
  const parts = [model.id]
  if (model.category !== 'text') parts.push(model.category_label)
  if (model.free) parts.push('免费')
  const extra = sourceLabel(model)
  return parts.join(' · ') + extra
}

/** 厂商里的型号按「分类 → 免费 → 名字」排序。 */
function sortModels(models: CatalogModel[]): CatalogModel[] {
  return [...models].sort((a, b) => {
    const ca = CATEGORY_ORDER.indexOf(a.category)
    const cb = CATEGORY_ORDER.indexOf(b.category)
    if (ca !== cb) return ca - cb
    const fa = a.free ? 0 : 1
    const fb = b.free ? 0 : 1
    if (fa !== fb) return fa - fb
    return a.id.toLowerCase().localeCompare(b.id.toLowerCase())
  })
}

/** 只展示配了密钥的厂商：没密钥的调不了，列出来只是噪音。 */
export function usableVendors(catalog: CatalogResponse | undefined): CatalogVendor[] {
  return (catalog?.vendors ?? []).filter((vendor) => vendor.available && vendor.models.length > 0)
}

/**
 * 把别名与动态发现的型号合成下拉框的分组。
 *
 * 第一组是模型注册表里的别名（路由入口），后面每个厂商一组，组内按功能分类排。
 */
export function buildModelGroups(
  models: ModelsResponse | undefined,
  catalog: CatalogResponse | undefined,
): ModelGroup[] {
  const groups: ModelGroup[] = []
  const aliases = Object.keys(models?.aliases ?? {}).sort()
  if (aliases.length > 0) {
    groups.push({
      group: '别名',
      choices: aliases.map((alias) => ({
        value: alias,
        label: `${alias}（按优先级自动选）`,
        group: '别名',
      })),
    })
  }
  for (const vendor of usableVendors(catalog)) {
    groups.push({
      group: vendor.name,
      choices: sortModels(vendor.models).map((model) => ({
        value: model.key,
        label: modelLabel(model),
        group: vendor.name,
      })),
    })
  }
  return groups
}

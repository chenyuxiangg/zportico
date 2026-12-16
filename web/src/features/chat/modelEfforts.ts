/**
 * 思考强度的档位选项：从目录或部署的能力里取出这个型号能用的档位。
 *
 * 纯函数，不碰 React：界面与测试都用它算选项，避免两处各算一套。
 */

import type { CatalogModel, CatalogResponse, ModelsResponse } from '../../api/types'

/** 「关思考」这一档在网关里的名字（后端 `reasoning_effort: "off"`）。 */
export const EFFORT_OFF = 'off'

/** 不指定档位：让厂商用它的默认档。 */
export const EFFORT_DEFAULT = 'default'

/** 档位的界面文案。 */
const LABELS: Record<string, string> = {
  minimal: '最低',
  low: '低',
  medium: '中',
  high: '高',
  xhigh: '很高',
  max: '最高',
  ultra: '极高',
  [EFFORT_OFF]: '关闭思考',
  [EFFORT_DEFAULT]: '默认',
}

/** 一个可选档位。 */
export interface EffortOption {
  /** 传给后端的 reasoning_effort；`default` 表示不传。 */
  value: string
  /** 界面文案。 */
  label: string
  /** 厂商默认档位时标一下。 */
  hint?: string
}

/** 档位文案。 */
export function effortLabel(value: string): string {
  return LABELS[value] ?? value
}

/** 当前选中型号的能力信息。 */
export interface ModelEffortInfo {
  /** 目录里的型号（目录里没有时是 undefined）。 */
  model?: CatalogModel
  /** 可用档位（低→高）。 */
  efforts: string[]
  /** 能不能关思考。 */
  canDisable: boolean
  /** 厂商默认档位。 */
  defaultEffort?: string | null
  /** 能力数据出处。 */
  source?: string | null
}

/** 部署上的能力字段（models.yaml 的 caps）。 */
interface DeploymentCaps {
  reasoning_efforts?: string[] | null
  default_reasoning_effort?: string | null
  thinking?: string | null
  capability_source?: string | null
}

/** 在目录里找型号。 */
function findCatalogModel(
  catalog: CatalogResponse | undefined,
  selected: string,
): CatalogModel | undefined {
  for (const vendor of catalog?.vendors ?? []) {
    for (const model of vendor.models ?? []) {
      if (model.key === selected) return model
      if (`${vendor.provider}/${model.id}` === selected) return model
    }
  }
  return undefined
}

/** 在注册表里找部署（别名或 provider/model 都算）。 */
function findDeploymentCaps(
  models: ModelsResponse | undefined,
  selected: string,
): DeploymentCaps | undefined {
  for (const deployments of Object.values(models?.aliases ?? {})) {
    for (const deployment of deployments ?? []) {
      if (`${deployment.provider}/${deployment.model}` === selected) {
        return (deployment.caps ?? undefined) as DeploymentCaps | undefined
      }
    }
  }
  return undefined
}

/**
 * 当前选中型号能用的档位。
 *
 * 先看目录（目录里有厂商文档/实测的能力），目录里没有再看部署上写的 caps。
 * 两者都没有 = 这个型号的能力没登记，界面不给档位（后端也会拒绝这样的请求）。
 */
export function effortInfoFor(
  catalog: CatalogResponse | undefined,
  models: ModelsResponse | undefined,
  selected: string | null,
): ModelEffortInfo {
  const empty: ModelEffortInfo = { efforts: [], canDisable: false }
  if (!selected) return empty
  const model = findCatalogModel(catalog, selected)
  const caps = findDeploymentCaps(models, selected)
  const efforts = model?.reasoning_efforts ?? caps?.reasoning_efforts ?? []
  const thinking = model?.thinking ?? caps?.thinking ?? null
  return {
    model,
    efforts: [...efforts],
    canDisable: thinking === 'optional',
    defaultEffort: model?.default_reasoning_effort ?? caps?.default_reasoning_effort ?? null,
    source: model?.capability_source ?? caps?.capability_source ?? null,
  }
}

/**
 * 档位选项列表：默认 + 厂商档位 + （可关思考时的）关闭思考。
 *
 * 没有档位的型号返回空数组——界面据此不显示选择器。
 */
export function effortOptions(info: ModelEffortInfo): EffortOption[] {
  if (!info.efforts.length && !info.canDisable) return []
  const options: EffortOption[] = [
    {
      value: EFFORT_DEFAULT,
      label: LABELS[EFFORT_DEFAULT],
      hint: info.defaultEffort ? `厂商默认 ${effortLabel(info.defaultEffort)}` : undefined,
    },
  ]
  for (const effort of info.efforts) {
    options.push({ value: effort, label: effortLabel(effort) })
  }
  if (info.canDisable) {
    options.push({ value: EFFORT_OFF, label: LABELS[EFFORT_OFF] })
  }
  return options
}

/**
 * 归一当前选中的档位：型号换了以后，原来那个档位可能已经不支持了。
 *
 * 不支持就退回「默认」（不传档位，让厂商自己决定）。
 */
export function normalizeEffort(value: string | null, info: ModelEffortInfo): string | null {
  if (!value || value === EFFORT_DEFAULT) return null
  const allowed = effortOptions(info).map((option) => option.value)
  return allowed.includes(value) ? value : null
}

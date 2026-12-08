import type { ModelsResponse } from '../../api/types'

/** 一个可选模型：直接对应模型注册表里的一个部署。 */
export interface ModelOption {
  /** 传给后端的 model 值：provider/model，注册表能精确命中这个部署 */
  value: string
  /** 界面显示：厂商与模型名 */
  label: string
  provider: string
  model: string
  /** 该部署是所在别名里 priority 最小的那条（别名首选） */
  preferred: boolean
}

/** 按别名分组的模型选项。 */
export interface ModelGroup {
  alias: string
  options: ModelOption[]
}

/**
 * 把模型注册表展平成「每个部署一个选项」，按别名分组。
 *
 * 别名本身是路由入口（一个别名下有多个部署，按 priority 选），只列别名
 * 会把同一别名下的其它部署藏起来；这里逐个部署列出来，界面才能直接选到
 * 具体的厂商与模型。选项值用 provider/model，注册表能精确命中该部署。
 */
export function buildModelGroups(models: ModelsResponse | undefined): ModelGroup[] {
  const aliases = models?.aliases ?? {}
  return Object.keys(aliases)
    .sort()
    .map((alias) => {
      const deployments = aliases[alias] ?? []
      const options = deployments.map((deployment, index) => ({
        value: `${deployment.provider}/${deployment.model}`,
        label: `${deployment.provider} / ${deployment.model}`,
        provider: deployment.provider,
        model: deployment.model,
        preferred: index === 0,
      }))
      return { alias, options }
    })
    .filter((group) => group.options.length > 0)
}

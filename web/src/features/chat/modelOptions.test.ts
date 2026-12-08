import { describe, expect, it } from 'vitest'

import type { ModelsResponse } from '../../api/types'
import { buildModelGroups } from './modelOptions'

const models: ModelsResponse = {
  aliases: {
    smart: [
      { provider: 'minimax', model: 'MiniMax-M4', priority: 1 },
      { provider: 'deepseek', model: 'deepseek-chat', priority: 2 },
    ],
    reasoning: [{ provider: 'kimi', model: 'kimi-k2.5', priority: 1 }],
  },
  routing: { default: 'smart' },
  default: 'smart',
}

describe('buildModelGroups', () => {
  it('按别名分组，把每个部署都列成独立选项', () => {
    const groups = buildModelGroups(models)
    expect(groups.map((group) => group.alias)).toEqual(['reasoning', 'smart'])
    const smart = groups.find((group) => group.alias === 'smart')
    expect(smart?.options.map((option) => option.value)).toEqual([
      'minimax/MiniMax-M4',
      'deepseek/deepseek-chat',
    ])
  })

  it('选项值是 provider/model，注册表能精确命中该部署', () => {
    const groups = buildModelGroups(models)
    const option = groups.find((group) => group.alias === 'smart')?.options[0]
    expect(option?.value).toBe('minimax/MiniMax-M4')
    expect(option?.provider).toBe('minimax')
    expect(option?.model).toBe('MiniMax-M4')
  })

  it('每个别名下 priority 最小的部署标记为首选', () => {
    const groups = buildModelGroups(models)
    const smart = groups.find((group) => group.alias === 'smart')
    expect(smart?.options[0].preferred).toBe(true)
    expect(smart?.options[1].preferred).toBe(false)
  })

  it('没有模型数据时返回空列表', () => {
    expect(buildModelGroups(undefined)).toEqual([])
  })

  it('别名下没有部署时不产出分组', () => {
    const empty: ModelsResponse = { aliases: { smart: [] }, routing: {} }
    expect(buildModelGroups(empty)).toEqual([])
  })
})

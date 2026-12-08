import { describe, expect, it } from 'vitest'

import type { CatalogResponse, ModelsResponse } from '../../api/types'
import { buildModelGroups, modelLabel, usableVendors } from './modelGroups'

const models: ModelsResponse = {
  aliases: {
    smart: [{ provider: 'minimax', model: 'MiniMax-M4', priority: 1 }],
    glm: [{ provider: 'zhipu', model: 'glm-4.7-flash', priority: 1 }],
  },
  routing: { default: 'smart' },
  default: 'smart',
}

const catalog: CatalogResponse = {
  vendors: [
    {
      provider: 'zhipu',
      name: '智谱 GLM',
      base_url: 'https://open.bigmodel.cn/api/paas/v4',
      available: true,
      error: null,
      note: '',
      models: [
        {
          id: 'glm-4.7-flash',
          key: 'zhipu/glm-4.7-flash',
          category: 'text',
          category_label: '文本',
          free: true,
          context_window: 200000,
          max_output_tokens: null,
          capabilities: [],
          input_cost_per_token: 0,
          output_cost_per_token: 0,
          sources: ['api'],
        },
        {
          id: 'glm-4.6v',
          key: 'zhipu/glm-4.6v',
          category: 'multimodal',
          category_label: '多模态',
          free: null,
          context_window: null,
          max_output_tokens: null,
          capabilities: ['vision'],
          input_cost_per_token: null,
          output_cost_per_token: null,
          sources: ['extra'],
        },
      ],
    },
    {
      provider: 'deepseek',
      name: 'DeepSeek',
      base_url: 'https://api.deepseek.com',
      available: false,
      error: '未配置密钥',
      note: '',
      models: [
        {
          id: 'deepseek-chat',
          key: 'deepseek/deepseek-chat',
          category: 'text',
          category_label: '文本',
          free: false,
          context_window: 131072,
          max_output_tokens: 8192,
          capabilities: ['tools'],
          input_cost_per_token: 0.000001,
          output_cost_per_token: 0.000002,
          sources: ['api'],
        },
      ],
    },
  ],
}

describe('模型目录分组', () => {
  it('别名一组，配了密钥的厂商各一组', () => {
    const groups = buildModelGroups(models, catalog)
    expect(groups.map((g) => g.group)).toEqual(['别名', '智谱 GLM'])
    expect(groups[0].choices.map((c) => c.value)).toEqual(['glm', 'smart'])
  })

  it('没配密钥的厂商不列出来', () => {
    expect(usableVendors(catalog).map((v) => v.provider)).toEqual(['zhipu'])
  })

  it('型号选项值是 provider/model', () => {
    const groups = buildModelGroups(models, catalog)
    const values = groups[1].choices.map((c) => c.value)
    expect(values).toContain('zhipu/glm-4.7-flash')
    expect(values).toContain('zhipu/glm-4.6v')
  })

  it('标签带功能分类与免费标记', () => {
    const groups = buildModelGroups(models, catalog)
    const labels = groups[1].choices.map((c) => c.label)
    expect(labels).toContain('glm-4.7-flash · 免费')
    expect(labels).toContain('glm-4.6v · 多模态 · 存量')
  })

  it('组内先对话模型、再按免费排', () => {
    const groups = buildModelGroups(models, catalog)
    const labels = groups[1].choices.map((c) => c.label)
    expect(labels[0]).toContain('免费')
  })

  it('纯文本型号不重复标分类', () => {
    expect(modelLabel(catalog.vendors[0].models[0])).toBe('glm-4.7-flash · 免费')
  })

  it('没有目录数据时只留别名组', () => {
    const groups = buildModelGroups(models, undefined)
    expect(groups.map((g) => g.group)).toEqual(['别名'])
  })
})

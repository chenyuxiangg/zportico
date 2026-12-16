import { describe, expect, it } from 'vitest'

import type { CatalogResponse, ModelsResponse } from '../../api/types'
import {
  EFFORT_DEFAULT,
  EFFORT_OFF,
  effortInfoFor,
  effortOptions,
  normalizeEffort,
} from './modelEfforts'

const catalog: CatalogResponse = {
  vendors: [
    {
      provider: 'minimax',
      name: 'MiniMax',
      base_url: 'https://api.minimax.cn/v1',
      available: true,
      error: null,
      note: '',
      models: [
        {
          id: 'MiniMax-M4',
          key: 'minimax/MiniMax-M4',
          category: 'text',
          category_label: '文本',
          free: null,
          context_window: 1000000,
          max_output_tokens: 262144,
          capabilities: ['reasoning'],
          reasoning_efforts: ['low', 'medium', 'high', 'xhigh', 'max'],
          default_reasoning_effort: 'max',
          thinking: 'always',
          capability_source: 'vendor',
          input_cost_per_token: null,
          output_cost_per_token: null,
          sources: ['api'],
        },
        {
          id: 'MiniMax-M3',
          key: 'minimax/MiniMax-M3',
          category: 'text',
          category_label: '文本',
          free: null,
          context_window: 1000000,
          max_output_tokens: 524288,
          capabilities: [],
          reasoning_efforts: [],
          default_reasoning_effort: null,
          thinking: 'optional',
          capability_source: 'vendor',
          input_cost_per_token: null,
          output_cost_per_token: null,
          sources: ['api'],
        },
      ],
    },
  ],
}

const models: ModelsResponse = {
  aliases: {
    smart: [
      {
        provider: 'minimax',
        model: 'MiniMax-M4',
        priority: 1,
        caps: {
          context_window: 1000000,
          reasoning_efforts: ['low', 'medium', 'high', 'xhigh', 'max'],
          default_reasoning_effort: 'max',
          thinking: 'always',
        },
      },
    ],
  },
  routing: { default: 'smart' },
  default: 'smart',
}

describe('effortInfoFor', () => {
  it('取目录里的档位与思考模式', () => {
    const info = effortInfoFor(catalog, models, 'minimax/MiniMax-M4')
    expect(info.efforts).toEqual(['low', 'medium', 'high', 'xhigh', 'max'])
    expect(info.canDisable).toBe(false)
    expect(info.defaultEffort).toBe('max')
    expect(info.source).toBe('vendor')
  })

  it('目录没有的型号退回部署上的 caps', () => {
    const info = effortInfoFor(catalog, models, 'minimax/MiniMax-M4-261017')
    expect(info.efforts).toEqual([])
  })

  it('型号没登记能力时给空档位', () => {
    const info = effortInfoFor(catalog, models, 'openai/gpt-4o-mini')
    expect(info.efforts).toEqual([])
    expect(info.canDisable).toBe(false)
  })

  it('没选型号时给空档位', () => {
    expect(effortInfoFor(catalog, models, null).efforts).toEqual([])
  })
})

describe('effortOptions', () => {
  it('强制思考的型号只有档位，没有「关闭思考」', () => {
    const options = effortOptions(effortInfoFor(catalog, models, 'minimax/MiniMax-M4'))
    expect(options.map((option) => option.value)).toEqual([
      EFFORT_DEFAULT,
      'low',
      'medium',
      'high',
      'xhigh',
      'max',
    ])
    expect(options[0].hint).toBe('厂商默认 最高')
  })

  it('可关思考的型号带「关闭思考」', () => {
    const options = effortOptions(effortInfoFor(catalog, models, 'minimax/MiniMax-M3'))
    expect(options.map((option) => option.value)).toEqual([EFFORT_DEFAULT, EFFORT_OFF])
    expect(options[1].label).toBe('关闭思考')
  })

  it('没有档位的型号不给选项（界面就不显示选择器）', () => {
    expect(effortOptions(effortInfoFor(catalog, models, 'openai/gpt-4o-mini'))).toEqual([])
  })
})

describe('normalizeEffort', () => {
  it('保留这个型号支持的档位', () => {
    const info = effortInfoFor(catalog, models, 'minimax/MiniMax-M4')
    expect(normalizeEffort('high', info)).toBe('high')
  })

  it('型号换了以后原来的档位不再支持就退回默认', () => {
    const info = effortInfoFor(catalog, models, 'minimax/MiniMax-M3')
    expect(normalizeEffort('high', info)).toBeNull()
  })

  it('默认档位与空值都不发档位', () => {
    const info = effortInfoFor(catalog, models, 'minimax/MiniMax-M4')
    expect(normalizeEffort(null, info)).toBeNull()
    expect(normalizeEffort(EFFORT_DEFAULT, info)).toBeNull()
  })
})

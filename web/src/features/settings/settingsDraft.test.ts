import { describe, expect, it } from 'vitest'

import type { DeploymentSetting } from '../../api/types'
import {
  aliasNames,
  draftsFromSnapshot,
  emptyVendorDraft,
  findPriorityProblem,
  fromVendorDraft,
  modelsPayload,
  parseList,
  toVendorDraft,
  vendorsPayload,
} from './settingsDraft'

describe('parseList', () => {
  it('按逗号与换行切分，去掉空白与空项', () => {
    expect(parseList('a, b ,c\n d ,, ')).toEqual(['a', 'b', 'c', 'd'])
  })

  it('空串得到空数组', () => {
    expect(parseList('   ')).toEqual([])
  })
})

describe('厂商草稿', () => {
  it('往返保持内容', () => {
    const vendor = {
      provider: 'zhipu',
      name: '智谱',
      base_url: 'https://open.bigmodel.cn/api/paas/v4',
      models_url: '',
      key: '${secret:ZHIPUAI_API_KEY}',
      extra_models: ['glm-4', 'glm-4-air'],
      note: '标准 Key',
    }
    expect(fromVendorDraft(toVendorDraft(vendor))).toEqual(vendor)
  })

  it('提交时丢掉没填 provider 的行', () => {
    const drafts = [
      emptyVendorDraft(),
      { ...emptyVendorDraft(), provider: 'kimi', base_url: 'https://api.moonshot.cn/v1' },
    ]
    expect(vendorsPayload(drafts).map((v) => v.provider)).toEqual(['kimi'])
  })
})

describe('别名草稿', () => {
  it('丢掉没填 provider 或 model 的部署', () => {
    const payload = modelsPayload({
      smart: [
        { provider: 'zhipu', model: 'glm-4.7', priority: 1 },
        { provider: '', model: 'glm-4.7', priority: 2 },
        { provider: 'zhipu', model: '', priority: 3 },
      ],
    })
    expect(payload.smart).toHaveLength(1)
    expect(payload.smart[0].model).toBe('glm-4.7')
  })

  it('priority 不是数字时兜底成 100', () => {
    const payload = modelsPayload({
      smart: [{ provider: 'zhipu', model: 'glm-4.7', priority: 'abc' as unknown as number }],
    })
    expect(payload.smart[0].priority).toBe(100)
  })

  it('priority 被清空时兜底成 100，不能变成 0', () => {
    // 清空输入框得到的是空串：Number('') 是 0，会把这个部署顶到最前面。
    const payload = modelsPayload({
      smart: [{ provider: 'zhipu', model: 'glm-4.7', priority: '' as unknown as number }],
    })
    expect(payload.smart[0].priority).toBe(100)
  })

  it('priority 缺失时兜底成 100', () => {
    const payload = modelsPayload({
      smart: [{ provider: 'zhipu', model: 'glm-4.7' } as unknown as DeploymentSetting],
    })
    expect(payload.smart[0].priority).toBe(100)
  })

  it('空别名与空部署列表被丢掉', () => {
    expect(modelsPayload({ '': [{ provider: 'zhipu', model: 'glm-4.7', priority: 1 }] })).toEqual({})
    expect(modelsPayload({ smart: [] })).toEqual({})
  })

  it('别名列表按字母序', () => {
    expect(aliasNames({ vision: [], smart: [], fast: [] })).toEqual(['fast', 'smart', 'vision'])
  })
})

describe('findPriorityProblem', () => {
  it('范围内的 priority 没问题', () => {
    expect(
      findPriorityProblem({
        smart: [
          { provider: 'zhipu', model: 'glm-4.7', priority: 0 },
          { provider: 'zhipu', model: 'glm-4.6', priority: 1_000_000 },
        ],
      }),
    ).toBeNull()
  })

  it('越界要报出是哪个部署', () => {
    const problem = findPriorityProblem({
      smart: [{ provider: 'zhipu', model: 'glm-4.7', priority: -1 }],
    })
    expect(problem).toContain('smart')
    expect(problem).toContain('zhipu/glm-4.7')
    expect(problem).toContain('-1')
  })

  it('超过上限也要拦下', () => {
    expect(
      findPriorityProblem({
        smart: [{ provider: 'zhipu', model: 'glm-4.7', priority: 1_000_001 }],
      }),
    ).toContain('priority')
  })

  it('空行不算问题（提交前会被丢掉）', () => {
    expect(
      findPriorityProblem({ smart: [{ provider: '', model: '', priority: -5 }] }),
    ).toBeNull()
  })
})

describe('draftsFromSnapshot', () => {
  it('从快照取出厂商、别名与默认别名', () => {
    const drafts = draftsFromSnapshot({
      config_path: '/x/portico.yaml',
      models_path: '/x/models.yaml',
      secrets_path: '/x/secrets.yaml',
      vendors: [
        {
          provider: 'zhipu',
          name: '智谱',
          base_url: 'https://x',
          models_url: '',
          key: '',
          extra_models: ['glm-4'],
          note: '',
        },
      ],
      models: { smart: [{ provider: 'zhipu', model: 'glm-4.7', priority: 1 }] },
      routing: { default: 'smart' },
      secrets: [],
    })
    expect(drafts.vendors[0].extra_models).toBe('glm-4')
    expect(drafts.defaultAlias).toBe('smart')
    expect(aliasNames(drafts.models)).toEqual(['smart'])
  })

  it('快照缺字段时不炸', () => {
    const drafts = draftsFromSnapshot({
      config_path: '',
      models_path: null,
      secrets_path: '',
      vendors: [],
      models: {},
      routing: {},
      secrets: [],
    })
    expect(drafts.vendors).toEqual([])
    expect(drafts.defaultAlias).toBe('')
  })
})

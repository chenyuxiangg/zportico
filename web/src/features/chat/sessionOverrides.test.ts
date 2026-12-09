import { describe, expect, it } from 'vitest'

import {
  PENDING_KEY,
  describeOverrides,
  draftFromOverrides,
  emptyDraft,
  isBlank,
  loadOverride,
  migratePending,
  overrideButtonLabel,
  overridesFromDraft,
  saveOverride,
  validateDraft,
} from './sessionOverrides'

function memoryStorage() {
  const data = new Map<string, string>()
  return {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => {
      data.set(key, value)
    },
    data,
  }
}

describe('草稿校验', () => {
  it('全空草稿等于没开覆盖', () => {
    expect(isBlank(emptyDraft())).toBe(true)
    expect(overridesFromDraft(emptyDraft())).toBeNull()
  })

  it('只给厂商或只给型号都要拦下', () => {
    expect(validateDraft({ ...emptyDraft(), provider: 'zhipu' })).toContain('型号')
    expect(validateDraft({ ...emptyDraft(), model: 'glm-4.7' })).toContain('厂商')
  })

  it('凭证只接受引用，明文要拦下', () => {
    const draft = { ...emptyDraft(), provider: 'zhipu', model: 'glm-4.7', credential: 'sk-plain' }
    expect(validateDraft(draft)).toContain('明文')
    expect(validateDraft({ ...draft, credential: '${secret:ZHIPUAI_API_KEY}' })).toBeNull()
  })

  it('带凭证就必须指定厂商', () => {
    expect(validateDraft({ ...emptyDraft(), credential: '${secret:X}' })).toContain('厂商')
  })

  it('超时要在 0 到 3600 秒之间', () => {
    const base = { ...emptyDraft(), provider: 'zhipu', model: 'glm-4.7' }
    expect(validateDraft({ ...base, timeout: '0' })).toContain('超时')
    expect(validateDraft({ ...base, timeout: '-3' })).toContain('超时')
    expect(validateDraft({ ...base, timeout: '4000' })).toContain('超时')
    expect(validateDraft({ ...base, timeout: 'abc' })).toContain('超时')
    expect(validateDraft({ ...base, timeout: '30' })).toBeNull()
  })

  it('透传字段必须是 JSON 对象', () => {
    const base = { ...emptyDraft(), provider: 'zhipu', model: 'glm-4.7' }
    expect(validateDraft({ ...base, vendor: '不是 JSON' })).toContain('JSON')
    expect(validateDraft({ ...base, vendor: '[1,2]' })).toContain('对象')
    expect(validateDraft({ ...base, vendor: '{"enable_thinking": true}' })).toBeNull()
  })
})

describe('草稿转网关形状', () => {
  it('厂商与型号成对带上，凭证挂在厂商名下', () => {
    const overrides = overridesFromDraft({
      ...emptyDraft(),
      provider: ' zhipu ',
      model: ' glm-4.7 ',
      base_url: ' https://open.bigmodel.cn/api/paas/v4 ',
      credential: '${secret:ZHIPUAI_API_KEY}',
      timeout: '30',
      vendor: '{"enable_thinking": true}',
    })

    expect(overrides).toEqual({
      provider: 'zhipu',
      model: 'glm-4.7',
      base_url: 'https://open.bigmodel.cn/api/paas/v4',
      credentials: { zhipu: '${secret:ZHIPUAI_API_KEY}' },
      timeout_s: 30,
      vendor: { enable_thinking: true },
    })
  })

  it('只填超时也能成一份覆盖', () => {
    expect(overridesFromDraft({ ...emptyDraft(), timeout: '15' })).toEqual({ timeout_s: 15 })
  })

  it('往返保持内容', () => {
    const overrides = {
      provider: 'zhipu',
      model: 'glm-4.7',
      credentials: { zhipu: '${secret:ZHIPUAI_API_KEY}' },
      timeout_s: 30,
    }
    expect(overridesFromDraft(draftFromOverrides(overrides))).toEqual(overrides)
  })
})

describe('描述', () => {
  it('没开覆盖时显示未启用', () => {
    expect(describeOverrides(null)).toBe('未启用')
  })

  it('列出生效的项', () => {
    const text = describeOverrides({
      provider: 'zhipu',
      model: 'glm-4.7',
      credentials: { zhipu: '${secret:X}' },
      timeout_s: 30,
    })
    expect(text).toContain('zhipu/glm-4.7')
    expect(text).toContain('自带凭证')
    expect(text).toContain('30s')
  })
})

describe('顶栏短标签', () => {
  it('没开覆盖时显示未启用', () => {
    expect(overrideButtonLabel(null)).toBe('未启用')
  })

  it('开了覆盖只显示已启用，长描述留给悬停提示', () => {
    expect(
      overrideButtonLabel({
        provider: 'zhipu',
        model: 'glm-4.7',
        credentials: { zhipu: '${secret:X}' },
        timeout_s: 30,
        vendor: { enable_thinking: false },
      }),
    ).toBe('已启用')
  })
})

describe('本地存取', () => {
  it('按会话 id 存取，清掉后读回 null', () => {
    const storage = memoryStorage()
    saveOverride(storage, 'sess-1', { provider: 'zhipu', model: 'glm-4.7' })

    expect(loadOverride(storage, 'sess-1')).toEqual({ provider: 'zhipu', model: 'glm-4.7' })
    expect(loadOverride(storage, 'sess-2')).toBeNull()

    saveOverride(storage, 'sess-1', null)
    expect(loadOverride(storage, 'sess-1')).toBeNull()
  })

  it('还没建会话时存在暂存键里', () => {
    const storage = memoryStorage()
    saveOverride(storage, null, { timeout_s: 10 })
    expect(loadOverride(storage, null)).toEqual({ timeout_s: 10 })
    expect(storage.data.get('portico.session-overrides')).toContain(PENDING_KEY)
  })

  it('会话建出来后暂存的覆盖挪到新会话名下', () => {
    const storage = memoryStorage()
    saveOverride(storage, null, { provider: 'zhipu', model: 'glm-4.7' })

    const migrated = migratePending(storage, 'sess-9')

    expect(migrated).toEqual({ provider: 'zhipu', model: 'glm-4.7' })
    expect(loadOverride(storage, 'sess-9')).toEqual({ provider: 'zhipu', model: 'glm-4.7' })
    expect(loadOverride(storage, null)).toBeNull()
  })

  it('存储不可用或内容坏掉时不炸', () => {
    expect(loadOverride(null, 'sess-1')).toBeNull()
    expect(() => saveOverride(null, 'sess-1', { timeout_s: 1 })).not.toThrow()

    const broken = memoryStorage()
    broken.data.set('portico.session-overrides', '{不是 JSON')
    expect(loadOverride(broken, 'sess-1')).toBeNull()
  })
})

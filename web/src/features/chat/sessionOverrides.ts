/**
 * 会话级请求覆盖：草稿、校验、存取。
 *
 * 覆盖只在「这个会话的每一轮」生效，不写回网关配置；存在浏览器本地（按会话 id），
 * 所以换设备看不到——这是有意的：凭证引用只是名字，真正的密钥在网关那边。
 */

import type { RequestOverrides } from '../../api/types'

/** 面板里的草稿：全部是文本，提交前再转成网关认的形状。 */
export interface OverrideDraft {
  provider: string
  model: string
  base_url: string
  /** `${secret:NAME}` 引用，或空串（用网关配置的厂商密钥）。 */
  credential: string
  /** 秒；空串表示用适配器默认值。 */
  timeout: string
  /** 透传字段的 JSON 文本；空串表示不带。 */
  vendor: string
}

export const EMPTY_DRAFT: OverrideDraft = {
  provider: '',
  model: '',
  base_url: '',
  credential: '',
  timeout: '',
  vendor: '',
}

/** 会话 id 还没建出来时的暂存键。 */
export const PENDING_KEY = '__new__'

const SECRET_REF_RE = /^\$\{secret:[A-Za-z_][A-Za-z0-9_]*\}$/
const STORAGE_KEY = 'portico.session-overrides'
export const MAX_TIMEOUT_S = 3600

export function emptyDraft(): OverrideDraft {
  return { ...EMPTY_DRAFT }
}

/** 网关形状 → 草稿。 */
export function draftFromOverrides(overrides: RequestOverrides | null): OverrideDraft {
  if (!overrides) return emptyDraft()
  const reference = Object.values(overrides.credentials ?? {})[0] ?? ''
  return {
    provider: overrides.provider ?? '',
    model: overrides.model ?? '',
    base_url: overrides.base_url ?? '',
    credential: reference,
    timeout: overrides.timeout_s === undefined ? '' : String(overrides.timeout_s),
    vendor:
      overrides.vendor && Object.keys(overrides.vendor).length > 0
        ? JSON.stringify(overrides.vendor)
        : '',
  }
}

/** 草稿有没有填东西；全空就等于没开覆盖。 */
export function isBlank(draft: OverrideDraft): boolean {
  return (
    draft.provider.trim() === '' &&
    draft.model.trim() === '' &&
    draft.base_url.trim() === '' &&
    draft.credential.trim() === '' &&
    draft.timeout.trim() === '' &&
    draft.vendor.trim() === ''
  )
}

/** 校验草稿；通过返回 null，否则返回给用户看的一句话。 */
export function validateDraft(draft: OverrideDraft): string | null {
  const provider = draft.provider.trim()
  const model = draft.model.trim()
  if (provider && !model) return '指定了厂商就要同时指定型号'
  if (model && !provider) return '指定了型号就要同时指定厂商'

  const credential = draft.credential.trim()
  if (credential && !SECRET_REF_RE.test(credential)) {
    return '凭证只能写 ${secret:NAME} 引用，不能写明文'
  }
  if (credential && !provider) {
    return '要带凭证就得先指定厂商'
  }

  const timeout = draft.timeout.trim()
  if (timeout) {
    const value = Number(timeout)
    if (!Number.isFinite(value) || value <= 0 || value > MAX_TIMEOUT_S) {
      return `超时要在 0 到 ${MAX_TIMEOUT_S} 秒之间`
    }
  }

  const vendor = draft.vendor.trim()
  if (vendor) {
    try {
      const parsed: unknown = JSON.parse(vendor)
      if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
        return '透传字段要写成 JSON 对象，例如 {"enable_thinking": true}'
      }
    } catch {
      return '透传字段不是合法 JSON'
    }
  }
  return null
}

/** 草稿 → 网关形状；草稿全空返回 null（这一轮不带覆盖）。 */
export function overridesFromDraft(draft: OverrideDraft): RequestOverrides | null {
  if (isBlank(draft)) return null
  const overrides: RequestOverrides = {}
  const provider = draft.provider.trim()
  const model = draft.model.trim()
  if (provider && model) {
    overrides.provider = provider
    overrides.model = model
  }
  const baseUrl = draft.base_url.trim()
  if (baseUrl) overrides.base_url = baseUrl
  const credential = draft.credential.trim()
  if (credential && provider) overrides.credentials = { [provider]: credential }
  const timeout = draft.timeout.trim()
  if (timeout) overrides.timeout_s = Number(timeout)
  const vendor = draft.vendor.trim()
  if (vendor) overrides.vendor = JSON.parse(vendor) as Record<string, unknown>
  return overrides
}

/** 一句话描述当前生效的覆盖，给顶栏按钮用。 */
export function describeOverrides(overrides: RequestOverrides | null): string {
  if (!overrides) return '未启用'
  const parts: string[] = []
  if (overrides.provider && overrides.model) parts.push(`${overrides.provider}/${overrides.model}`)
  if (overrides.credentials && Object.keys(overrides.credentials).length > 0) parts.push('自带凭证')
  if (overrides.timeout_s !== undefined) parts.push(`${overrides.timeout_s}s`)
  if (overrides.vendor && Object.keys(overrides.vendor).length > 0) parts.push('透传字段')
  return parts.join(' · ') || '未启用'
}

/**
 * 顶栏按钮的短标签。
 *
 * 顶栏在 1280 宽度下只富余几十像素，把 describeOverrides 的长描述塞进按钮会把
 * 「重载 / 工具 / 对话 / 事件流 / 设置」挤成竖排；详情留给悬停提示与面板。
 */
export function overrideButtonLabel(overrides: RequestOverrides | null): string {
  return overrides ? '已启用' : '未启用'
}

// ---------- 本地存取（按会话 id） ----------

interface StorageLike {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
}

function readAll(storage: StorageLike | null): Record<string, RequestOverrides> {
  if (!storage) return {}
  try {
    const raw = storage.getItem(STORAGE_KEY)
    if (!raw) return {}
    const parsed: unknown = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? (parsed as Record<string, RequestOverrides>) : {}
  } catch {
    return {}
  }
}

export function loadOverride(
  storage: StorageLike | null,
  sessionId: string | null,
): RequestOverrides | null {
  const all = readAll(storage)
  return all[sessionId ?? PENDING_KEY] ?? null
}

export function saveOverride(
  storage: StorageLike | null,
  sessionId: string | null,
  overrides: RequestOverrides | null,
): void {
  if (!storage) return
  const all = readAll(storage)
  const key = sessionId ?? PENDING_KEY
  if (overrides) {
    all[key] = overrides
  } else {
    delete all[key]
  }
  try {
    storage.setItem(STORAGE_KEY, JSON.stringify(all))
  } catch {
    // 存不下（隐私模式、配额满）就只在本次页面里生效，不打断用户
  }
}

/** 会话建出来后，把暂存的覆盖挪到新会话名下。 */
export function migratePending(
  storage: StorageLike | null,
  sessionId: string,
): RequestOverrides | null {
  const all = readAll(storage)
  const pending = all[PENDING_KEY]
  if (!pending) return null
  delete all[PENDING_KEY]
  all[sessionId] = pending
  if (storage) {
    try {
      storage.setItem(STORAGE_KEY, JSON.stringify(all))
    } catch {
      // 同上
    }
  }
  return pending
}

/**
 * 设置页（v3，参考 DSH 的 Models 页层次）：
 *
 *   设置
 *   ├─ 模型与检索：模型（服务商列表 + 编辑器卡片）/ Web 搜索 / 价目表
 *   ├─ 能力与集成：技能（启停 + 上传安装）/ MCP（mcp_servers.json）
 *   ├─ 安全与授权：沙箱与 agent / 工作令牌 / 授权审计
 *   ├─ 偏好：外观
 *   └─ 高级（原文预览 + 密钥兜底管理）
 *
 * 窄屏（<768px）不再横向滚动 tab，改成一个原生 select（分组用 optgroup）。
 * 离开设置页前比较快照：有未保存修改时确认，浏览器关闭/刷新走 beforeunload。
 *
 * 服务商卡片以 API key 为主字段（只写不回显），模型列表与「自定义设置」折叠在卡内；
 * 同一时间只打开一张编辑器卡片。所有写入仍走网关的唯一写入器。
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '../../api/client'
import type { SettingsRaw, SettingsWriteResponse, VendorSetting } from '../../api/types'
import { MOBILE_QUERY, useMediaQuery } from '../../lib/useMediaQuery'
import { useThemeStore } from '../../lib/theme'
import { Button } from '../../components/Button'
import { ChevronIcon } from '../../components/icons'
import { McpSettings } from './McpSettings'
import { PricingSettings } from './PricingSettings'
import { WebSearchSettings } from './WebSearchSettings'
import { WorkTokenSettings } from './WorkTokenSettings'
import { AuthzAuditSettings } from './AuthzAuditSettings'
import { draftsFromSnapshot, emptyVendorDraft, vendorsPayload, type VendorDraft } from './settingsDraft'
import {
  agentDraftDirty,
  isDirty,
  providerDraftDirty,
  vendorsDirty,
  type AgentDraft,
} from './settingsDirty'

type Tab =
  | 'models'
  | 'search'
  | 'pricing'
  | 'sandbox'
  | 'tokens'
  | 'audit'
  | 'skills'
  | 'mcp'
  | 'appearance'
  | 'advanced'

/**
 * 导航分组：tab key 与内容不变，只把 9 个平铺项收进 5 组。
 * 桌面端渲染「分组标题 + 组内 tab」，窄屏改成一个原生 select。
 */
const TAB_GROUPS: { label: string; tabs: { key: Tab; label: string }[] }[] = [
  {
    label: '模型与检索',
    tabs: [
      { key: 'models', label: '模型' },
      { key: 'search', label: 'Web 搜索' },
      { key: 'pricing', label: '价目表' },
    ],
  },
  {
    label: '能力与集成',
    tabs: [
      { key: 'skills', label: '技能' },
      { key: 'mcp', label: 'MCP' },
    ],
  },
  {
    label: '安全与授权',
    tabs: [
      { key: 'sandbox', label: '沙箱与 agent' },
      { key: 'tokens', label: '工作令牌' },
      { key: 'audit', label: '授权审计' },
    ],
  },
  { label: '偏好', tabs: [{ key: 'appearance', label: '外观' }] },
  { label: '高级', tabs: [{ key: 'advanced', label: '高级' }] },
]

const TABS = TAB_GROUPS.flatMap((group) => group.tabs)

const INPUT =
  'w-full rounded-md border border-line-strong bg-surface px-2 py-1 text-13 text-ink placeholder:text-ink-3 focus:outline-none'
const MONO_INPUT = `${INPUT} font-mono`

interface FieldProps {
  label: string
  value: string
  onChange?: (value: string) => void
  placeholder?: string
  type?: string
  list?: string
  min?: number
  max?: number
  step?: string | number
  readOnly?: boolean
}

function Field({
  label,
  value,
  onChange,
  placeholder,
  type = 'text',
  list,
  min,
  max,
  step,
  readOnly,
}: FieldProps) {
  return (
    <label className="flex flex-col gap-1 text-12 text-ink-3">
      {label}
      <input
        className={INPUT}
        type={type}
        value={value}
        placeholder={placeholder}
        list={list}
        min={min}
        max={max}
        step={step}
        readOnly={readOnly}
        onChange={(event) => onChange?.(event.target.value)}
      />
    </label>
  )
}

function describe(result: SettingsWriteResponse): string {
  const parts = [`已写入 ${result.write.path}`]
  if (result.write.backup) parts.push(`原文件备份在 ${result.write.backup}`)
  if (result.applied.reloaded.length > 0) parts.push(`已重载 ${result.applied.reloaded.join('、')}`)
  if (result.applied.skipped.length > 0) parts.push(`未生效：${result.applied.skipped.join('；')}`)
  return parts.join('；')
}

/** 从 provider 推导密钥名：zhipu → ZHIPU_API_KEY。 */
function secretNameFor(provider: string): string {
  const base = provider
    .trim()
    .toUpperCase()
    .replace(/[^A-Z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '')
  const name = `${base || 'PROVIDER'}_API_KEY`
  return /^[A-Za-z_]/.test(name) ? name : `P_${name}`
}

interface ProviderEditorState {
  /** 正在编辑的草稿在列表里的下标；null = 新增。 */
  index: number | null
  draft: VendorDraft
  /** 新输入的 API key（只写）；空表示不改。 */
  secretValue: string
  /** 勾选后删除已保存的密钥。 */
  removeSecret: boolean
  /** 自定义设置折叠是否展开。 */
  advancedOpen: boolean
  /** 正在编辑的模型行（允许空行，不能从草稿字符串重新推导，否则空输入框会被过滤掉）。 */
  extraRows: string[]
}

interface SectionHeaderProps {
  title: string
  hint?: string | null
  children?: React.ReactNode
}

function SectionHeader({ title, hint, children }: SectionHeaderProps) {
  return (
    <div className="flex flex-wrap items-center gap-2 border-b border-line pb-2">
      <h2 className="text-15 font-semibold text-ink">{title}</h2>
      {hint ? (
        <span className="truncate text-12 text-ink-3" title={hint}>
          {hint}
        </span>
      ) : null}
      <div className="ml-auto flex items-center gap-2">{children}</div>
    </div>
  )
}

/** 服务商 / 别名共用的一行：左侧状态点 + 名称 + 右侧摘要与动作。 */
function ListRow({
  dot,
  title,
  meta,
  badges,
  actions,
  onClick,
}: {
  dot?: 'ok' | 'bad' | 'idle'
  title: React.ReactNode
  meta?: React.ReactNode
  badges?: React.ReactNode
  actions?: React.ReactNode
  onClick?: () => void
}) {
  const dotColor = dot === 'ok' ? 'bg-ok' : dot === 'bad' ? 'bg-bad' : 'bg-line-strong'
  return (
    <div className="flex items-center gap-2 border-b border-line px-2.5 py-2 last:border-b-0 hover:bg-surface-2">
      {dot ? <span className={`h-2 w-2 shrink-0 rounded-full ${dotColor}`} aria-hidden="true" /> : null}
      <button type="button" onClick={onClick} className="flex min-w-0 flex-1 items-center gap-2 text-left">
        <span className="min-w-0 flex-1 truncate text-13 text-ink">{title}</span>
        {meta ? (
          <span className="hidden min-w-0 max-w-[46%] truncate text-12 text-ink-3 sm:block">{meta}</span>
        ) : null}
        {badges}
      </button>
      {actions ? <div className="flex shrink-0 items-center gap-1">{actions}</div> : null}
    </div>
  )
}

export function SettingsPage({
  onClose,
  sessionId,
}: {
  onClose: () => void
  sessionId?: string | null
}) {
  const queryClient = useQueryClient()
  const settingsQuery = useQuery({ queryKey: ['settings'], queryFn: api.settings })
  const agentQuery = useQuery({ queryKey: ['settings-agent'], queryFn: api.agentSettings, retry: false })
  const skillsQuery = useQuery({
    queryKey: ['skills', sessionId],
    queryFn: () => api.listSkills(sessionId ?? undefined),
    retry: false,
  })
  const catalogQuery = useQuery({ queryKey: ['catalog'], queryFn: api.catalog, staleTime: 60_000 })
  const themeMode = useThemeStore((state) => state.mode)
  const setThemeMode = useThemeStore((state) => state.setMode)

  const [tab, setTab] = useState<Tab>('models')
  /** 访问过的分区保持挂载：切走再回来时，子组件的草稿不会丢。 */
  const [visitedTabs, setVisitedTabs] = useState<Set<Tab>>(() => new Set<Tab>(['models']))
  /** 子组件自己的未保存草稿（Web 搜索 / MCP / 工作令牌 / 价目表）。 */
  const [childDirty, setChildDirty] = useState({
    search: false,
    mcp: false,
    tokens: false,
    pricing: false,
  })
  const changeTab = (next: Tab) => {
    setTab(next)
    setVisitedTabs((current) => {
      if (current.has(next)) return current
      const updated = new Set(current)
      updated.add(next)
      return updated
    })
  }
  const [vendors, setVendors] = useState<VendorDraft[] | null>(null)
  const [providerEditor, setProviderEditor] = useState<ProviderEditorState | null>(null)
  const [confirmDelete, setConfirmDelete] = useState<number | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [rawOpen, setRawOpen] = useState<'config' | 'models' | 'budgets' | null>(null)
  const [raw, setRaw] = useState<SettingsRaw | null>(null)
  const [rawError, setRawError] = useState<string | null>(null)
  const skillFileRef = useRef<HTMLInputElement | null>(null)
  const [skillOverwrite, setSkillOverwrite] = useState(false)
  const [secretName, setSecretName] = useState('')
  const [secretValue, setSecretValue] = useState('')
  const [agentDraft, setAgentDraft] = useState<AgentDraft | null>(null)
  /** 子代理模型选了「自定义」：显示输入框，允许填注册表之外的型号。 */
  const [customSubagentModel, setCustomSubagentModel] = useState(false)

  const snapshot = settingsQuery.data
  const isMobile = useMediaQuery(MOBILE_QUERY)

  /** 服务商快照草稿：脏检测的比较基准（不随后续轮询覆盖本地编辑）。 */
  const savedVendors = useMemo(
    () => (settingsQuery.data ? draftsFromSnapshot(settingsQuery.data).vendors : []),
    [settingsQuery.data],
  )

  /**
   * 子代理模型的下拉候选，按「别名 / provider/model / 裸模型名」分组。
   * 三组都是 models.yaml 里已配置的部署；只是选择器，不做写入白名单——
   * 注册表也能按目录里发现的型号直接路由。
   */
  const subagentModelGroups = useMemo(() => {
    const models = settingsQuery.data?.models ?? {}
    const deployments = Object.values(models).flat()
    const aliases = Object.keys(models).sort()
    const keys = [...new Set(deployments.map((item) => `${item.provider}/${item.model}`))].sort()
    const bare = [...new Set(deployments.map((item) => item.model))].sort()

    // 同一个值只出现一次：别名 > provider/model > 裸模型名。
    const seen = new Set(aliases)
    const keyOptions: string[] = []
    for (const key of keys) {
      if (seen.has(key)) continue
      seen.add(key)
      keyOptions.push(key)
    }
    const bareOptions: string[] = []
    for (const model of bare) {
      // 带斜杠的型号无法和 provider/model 区分，放在「具体部署」组里。
      if (seen.has(model) || model.includes('/')) continue
      seen.add(model)
      bareOptions.push(model)
    }
    return [
      { label: '别名', options: aliases },
      { label: '具体部署（provider/model）', options: keyOptions },
      { label: '裸模型名', options: bareOptions },
    ].filter((group) => group.options.length > 0)
  }, [settingsQuery.data])

  const subagentModelOptions = useMemo(
    () => subagentModelGroups.flatMap((group) => group.options),
    [subagentModelGroups],
  )
  const subagentModelValue = agentDraft?.subagentModel.trim() ?? ''
  /** 已保存/已填写的值不在列表里（目录里发现的型号）时也进自定义模式，避免被下拉吞掉。 */
  const subagentModelIsCustom =
    customSubagentModel ||
    (subagentModelValue !== '' && !subagentModelOptions.includes(subagentModelValue))

  /** 路由表里没有的写法仍然允许（目录发现的型号能直接路由），只做提示。 */
  const subagentModelUnknown =
    subagentModelValue !== '' &&
    settingsQuery.data !== undefined &&
    !subagentModelOptions.includes(subagentModelValue)

  // 快照第一次到达时把草稿填上；之后以用户编辑为准，不被轮询覆盖
  useEffect(() => {
    if (!settingsQuery.data || vendors !== null) return
    setVendors(draftsFromSnapshot(settingsQuery.data).vendors)
  }, [settingsQuery.data, vendors])

  useEffect(() => {
    if (!agentQuery.data || agentDraft !== null) return
    const agent = agentQuery.data
    setAgentDraft({
      rootsText: agent.allowed_roots.join('\n'),
      defaultWorkspace: agent.default_workspace,
      worktreesRoot: agent.worktrees_root,
      gitMirror: agent.git_mirror ?? '',
      maxTurnTokens: String(agent.max_turn_input_tokens ?? 0),
      maxTurnCost: String(agent.max_turn_cost ?? 0),
      maxTurnRounds: String(agent.max_turn_rounds ?? 0),
      detachedTurnTokens: String(agent.detached_max_turn_input_tokens ?? 0),
      detachedTurnCost: String(agent.detached_max_turn_cost ?? 0),
      allowBash: agent.allow_bash_sandbox,
      bashSandbox: agent.bash_sandbox ?? 'auto',
      sandboxNetwork: agent.sandbox_network ?? true,
      skillsText: agent.skills_dirs.join('\n'),
      graphPathsText: agent.graph_paths.join('\n'),
      approvalMode: agent.approval_mode ?? 'manual',
      autoResume: agent.auto_resume ?? 'ask',
      autoResumeUnsettled: agent.auto_resume_unsettled ?? 'ask',
      autoResumeSettleMs: String(agent.auto_resume_settle_ms ?? 60000),
      autoResumeConcurrency: String(agent.auto_resume_concurrency ?? 2),
      autoResumeSelectionLimit: String(agent.auto_resume_selection_limit ?? 10),
      autoApproveText: agent.auto_approve.join('\n'),
      allowProjectRelax: agent.allow_project_relax ?? false,
      subagentModel: agent.subagent_model ?? '',
      extensionsText: (agent.deliverable_extensions ?? []).join('\n'),
    })
  }, [agentQuery.data, agentDraft])

  // ---------- 未保存保护 ----------

  /** 打开中的服务商编辑器：新增、与快照不一致、改过密钥，都算未保存。 */
  const providerEditorDirty =
    providerEditor !== null &&
    providerDraftDirty(
      // 模型行存在 extraRows 里（允许空行），保存时才拼回 extra_models
      { ...providerEditor.draft, extra_models: providerEditor.extraRows.join(', ') },
      providerEditor.index === null ? null : savedVendors[providerEditor.index] ?? null,
      providerEditor.secretValue.trim().length > 0 || providerEditor.removeSecret,
    )

  const dirty = isDirty({
    vendorsDirty: vendors !== null && vendorsDirty(vendors, savedVendors),
    agentDirty: agentDraft !== null && agentDraftDirty(agentDraft, agentQuery.data),
    providerDirty: providerEditorDirty,
    searchDirty: childDirty.search,
    mcpDirty: childDirty.mcp,
    tokensDirty: childDirty.tokens,
    pricingDirty: childDirty.pricing,
  })

  // 刷新 / 关闭标签页时由浏览器弹原生确认；只有脏的时候才挂监听。
  useEffect(() => {
    if (!dirty) return
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => window.removeEventListener('beforeunload', onBeforeUnload)
  }, [dirty])

  /** 「返回对话」：有未保存修改先确认，取消则留在设置页。 */
  const requestClose = () => {
    if (dirty && !window.confirm('有未保存的修改，确定离开设置？')) return
    onClose()
  }

  const refresh = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['settings'] }),
      queryClient.invalidateQueries({ queryKey: ['settings-agent'] }),
      queryClient.invalidateQueries({ queryKey: ['models'] }),
      queryClient.invalidateQueries({ queryKey: ['catalog'] }),
      // 产出卡片的后缀白名单来自 agent 段：改完回到对话，卡片要按新白名单重算。
      queryClient.invalidateQueries({ queryKey: ['turn-files'] }),
    ])
  }

  const run = async (action: () => Promise<string>) => {
    if (busy) return false
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      setNotice(await action())
      await refresh()
      return true
    } catch (err) {
      setError(err instanceof Error ? err.message : '操作失败')
      return false
    } finally {
      setBusy(false)
    }
  }

  const catalogModels = (provider: string) =>
    (catalogQuery.data?.vendors ?? []).find((item) => item.provider === provider.trim())?.models ?? []

  /** 上传技能：只选一个文件（.zip 装多个，SKILL.md 装单个），走裸流不用 multipart。 */
  const uploadSkill = (file: File) =>
    run(async () => {
      const result = await api.installSkill(file, skillOverwrite)
      await skillsQuery.refetch()
      const replaced = result.replaced.length > 0 ? `，覆盖了 ${result.replaced.join('、')}` : ''
      return `已安装 ${result.installed.join('、')}${replaced} → ${result.dir}`
    })

  const toggleRaw = async (file: 'config' | 'models' | 'budgets') => {
    if (rawOpen === file) {
      setRawOpen(null)
      setRaw(null)
      return
    }
    setRawOpen(file)
    setRawError(null)
    try {
      setRaw(await api.settingsRaw(file))
    } catch (err) {
      setRaw(null)
      setRawError(err instanceof Error ? err.message : '读取原文失败')
    }
  }

  // ---------- 服务商编辑器 ----------

  const openProviderEditor = (index: number | null) => {
    const draft = index === null ? emptyVendorDraft() : { ...(vendors ?? [])[index] }
    if (!draft) return
    setConfirmDelete(null)
    setProviderEditor({
      index,
      draft,
      secretValue: '',
      removeSecret: false,
      advancedOpen: false,
      extraRows: draft.extra_models
        .split(',')
        .map((item) => item.trim())
        .filter(Boolean),
    })
  }

  const patchProviderDraft = (patch: Partial<VendorDraft>) =>
    setProviderEditor((state) => (state ? { ...state, draft: { ...state.draft, ...patch } } : state))

  const saveProvider = () => {
    const editor = providerEditor
    if (!editor || !vendors) return
    const draft = editor.draft
    const provider = draft.provider.trim()
    if (!provider) {
      setError('provider 不能为空')
      return
    }
    if (!draft.base_url.trim()) {
      setError('base_url 不能为空')
      return
    }
    if (editor.index === null && vendors.some((item) => item.provider.trim() === provider)) {
      setError(`厂商 ${provider} 已存在`)
      return
    }
    const existingRef = /^\$\{secret:([A-Za-z_][A-Za-z0-9_]*)\}$/.exec(draft.key.trim())
    const secretName = existingRef ? existingRef[1] : secretNameFor(provider)
    let keyRef = draft.key.trim()
    if (editor.secretValue.trim()) keyRef = `\${secret:${secretName}}`
    if (editor.removeSecret) keyRef = ''
    const extra = editor.extraRows.map((item) => item.trim()).filter(Boolean)
    const nextVendor: VendorDraft = { ...draft, provider, key: keyRef, extra_models: extra.join(', ') }

    const nextVendors = [...vendors]
    if (editor.index === null) nextVendors.push(nextVendor)
    else nextVendors[editor.index] = nextVendor

    void (async () => {
      const ok = await run(async () => {
        if (editor.secretValue.trim()) {
          await api.putSecret(secretName, editor.secretValue.trim())
        }
        if (editor.removeSecret && !editor.secretValue.trim()) {
          try {
            await api.deleteSecret(secretName)
          } catch {
            // 密钥本来就不存在：不算失败
          }
        }
        return describe(await api.putVendors(vendorsPayload(nextVendors)))
      })
      if (ok) {
        setVendors(nextVendors)
        setProviderEditor(null)
      }
    })()
  }

  const deleteProvider = (index: number) => {
    if (!vendors) return
    const nextVendors = vendors.filter((_, i) => i !== index)
    void (async () => {
      const ok = await run(async () => describe(await api.putVendors(vendorsPayload(nextVendors))))
      if (ok) {
        setVendors(nextVendors)
        setConfirmDelete(null)
      }
    })()
  }

  const providerSaved = (provider: string): VendorSetting | undefined =>
    snapshot?.vendors.find((item) => item.provider === provider.trim())

  const modelCount = useMemo(() => {
    const out: Record<string, number> = {}
    for (const vendor of catalogQuery.data?.vendors ?? []) out[vendor.provider] = vendor.models?.length ?? 0
    return out
  }, [catalogQuery.data])

  const renderProviderEditor = () => {
    if (!providerEditor) return null
    const { draft, index, extraRows } = providerEditor
    const saved = providerSaved(draft.provider)
    const discovered = catalogModels(draft.provider)
    return (
      <div className="flex flex-col gap-4 rounded-[var(--radius-card)] border border-line bg-surface p-4 shadow-card">
        <div className="flex items-center gap-2">
          <h3 className="text-15 font-semibold text-ink">
            {index === null ? '添加模型服务商' : `编辑 ${draft.name || draft.provider}`}
          </h3>
          <span className="text-12 text-ink-3">
            {index === null ? '保存后自动探测模型目录' : draft.provider}
          </span>
          <div className="ml-auto flex items-center gap-2">
            <Button size="sm" onClick={() => setProviderEditor(null)} disabled={busy}>
              取消
            </Button>
            <Button variant="primary" size="sm" onClick={saveProvider} disabled={busy}>
              保存
            </Button>
          </div>
        </div>

        {/* API key 是主字段（DSH 的层次）：键入即替换，留空保留现有 */}
        <label className="flex flex-col gap-1 text-12 text-ink-3">
          API Key
          <input
            className={MONO_INPUT}
            type="password"
            autoComplete="new-password"
            value={providerEditor.secretValue}
            placeholder={
              saved?.key_configured
                ? '已保存（不回显）；输入新值可替换'
                : '输入 API key，写入 secrets.yaml（0600）'
            }
            onChange={(event) =>
              setProviderEditor({ ...providerEditor, secretValue: event.target.value })
            }
          />
          {saved ? (
            <label className="flex items-center gap-2 text-12 text-ink-3">
              <input
                type="checkbox"
                checked={providerEditor.removeSecret}
                onChange={(event) =>
                  setProviderEditor({ ...providerEditor, removeSecret: event.target.checked })
                }
              />
              删除已保存的密钥（保存后生效）
            </label>
          ) : null}
        </label>

        {/* 模型列表（DSH 把模型放在服务商卡片里） */}
        <div className="flex flex-col gap-2">
          <div className="flex items-center gap-2">
            <span className="text-13 font-medium text-ink">模型</span>
            <span className="text-12 text-ink-3">
            {discovered.length + extraRows.length}
          </span>
            <button
              type="button"
              className="ml-auto text-12 text-accent hover:underline"
              onClick={() =>
                setProviderEditor({ ...providerEditor, extraRows: [...extraRows, ''] })
              }
            >
              ＋ 添加模型
            </button>
          </div>
          {extraRows.length ? (
            <div className="overflow-hidden rounded-[10px] border border-line">
              {extraRows.map((model, modelIndex) => (
                <div key={modelIndex} className="flex items-center gap-2 border-b border-line px-2 py-1.5 last:border-b-0">
                  <input
                    value={model}
                    placeholder="模型 id"
                    onChange={(event) => {
                      const next = [...extraRows]
                      next[modelIndex] = event.target.value
                      setProviderEditor({ ...providerEditor, extraRows: next })
                    }}
                    className={MONO_INPUT}
                  />
                  <Button
                    variant="ghost"
                    size="sm"
                    aria-label="删除这个模型"
                    onClick={() =>
                      setProviderEditor({
                        ...providerEditor,
                        extraRows: extraRows.filter((_, i) => i !== modelIndex),
                      })
                    }
                  >
                    ✕
                  </Button>
                </div>
              ))}
            </div>
          ) : null}
        </div>

        {/* 自定义设置（折叠，DSH 的 Customized settings） */}
        <div className="rounded-[10px] border border-line">
          <button
            type="button"
            onClick={() =>
              setProviderEditor({ ...providerEditor, advancedOpen: !providerEditor.advancedOpen })
            }
            aria-expanded={providerEditor.advancedOpen}
            className="flex w-full items-center gap-2 px-3 py-2 text-left text-13 text-ink-2 hover:bg-surface-2"
          >
            <span className="font-medium text-ink">自定义设置</span>
            <ChevronIcon
              className={`ml-auto h-3.5 w-3.5 text-ink-3 transition-transform duration-150 ${
                providerEditor.advancedOpen ? 'rotate-180' : ''
              }`}
            />
          </button>
          {providerEditor.advancedOpen ? (
            <div className="grid grid-cols-1 gap-3 border-t border-line bg-surface-2 px-3 py-3 sm:grid-cols-2">
              <Field
                label="provider"
                value={draft.provider}
                onChange={(value) => patchProviderDraft({ provider: value })}
                placeholder="zhipu"
                readOnly={index !== null}
              />
              <Field
                label="显示名"
                value={draft.name}
                onChange={(value) => patchProviderDraft({ name: value })}
                placeholder="智谱 GLM"
              />
              <Field
                label="base_url"
                value={draft.base_url}
                onChange={(value) => patchProviderDraft({ base_url: value })}
                placeholder="https://open.bigmodel.cn/api/paas/v4"
              />
              <Field
                label="models_url"
                value={draft.models_url}
                onChange={(value) => patchProviderDraft({ models_url: value })}
              />
              <Field
                label="备注"
                value={draft.note}
                onChange={(value) => patchProviderDraft({ note: value })}
              />
              <Field
                label="key 引用"
                value={draft.key}
                onChange={(value) => patchProviderDraft({ key: value })}
                placeholder="${secret:ZHIPU_API_KEY}"
              />
            </div>
          ) : null}
        </div>
      </div>
    )
  }

  const renderProvidersPage = () => (
    <section className="flex flex-col gap-3">
      <SectionHeader title="模型服务商">
        <Button variant="primary" size="sm" disabled={busy} onClick={() => openProviderEditor(null)}>
          ＋ 添加模型服务商
        </Button>
      </SectionHeader>

      {providerEditor ? renderProviderEditor() : null}

      <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
        {(vendors ?? []).length === 0 ? (
          <p className="px-3 py-3 text-13 text-ink-3">还没有模型服务商；点右上角添加一个。</p>
        ) : null}
        {(vendors ?? []).map((vendor, index) => {
          const saved = providerSaved(vendor.provider)
          const status = saved?.key ? (saved.key_configured ? '已配置' : '未配置') : '无密钥'
          const modelsCount = saved ? modelCount[vendor.provider] ?? 0 : 0
          return (
            <ListRow
              key={index}
              dot={saved?.key_configured ? 'ok' : saved?.key ? 'bad' : 'idle'}
              title={vendor.name || vendor.provider || '未命名服务商'}
              meta={
                <>
                  {vendor.provider}
                  {` · key ${status}`}
                  {saved ? ` · ${modelsCount} 模型` : ''}
                </>
              }
              badges={
                saved ? null : (
                  <span className="shrink-0 rounded bg-accent-soft px-1 py-px text-11 text-accent">
                    未保存
                  </span>
                )
              }
              onClick={() => openProviderEditor(index)}
              actions={
                confirmDelete === index ? (
                  <>
                    <Button variant="danger" size="sm" disabled={busy} onClick={() => deleteProvider(index)}>
                      确认删除
                    </Button>
                    <Button variant="ghost" size="sm" onClick={() => setConfirmDelete(null)}>
                      取消
                    </Button>
                  </>
                ) : (
                  <>
                    <Button variant="ghost" size="sm" onClick={() => openProviderEditor(index)}>
                      编辑
                    </Button>
                    <Button variant="ghost" size="sm" onClick={() => setConfirmDelete(index)}>
                      删除
                    </Button>
                  </>
                )
              }
            />
          )
        })}
      </div>
      <p className="text-12 text-ink-3">
      </p>
    </section>
  )

  return (
    <div className="flex h-full min-h-0 flex-col md:flex-row">
      {/* 导航：桌面在左侧按组展开；窄屏（<768px）换成一个原生 select，不做横向滚动 */}
      <aside className="flex w-full shrink-0 flex-col border-b border-line bg-surface-2 md:w-[200px] md:border-b-0 md:border-r">
        <div className="flex items-center gap-2 px-4 pb-1 pt-3 md:pb-2 md:pt-4">
          <span className="text-15 font-semibold text-ink">设置</span>
          <button
            type="button"
            onClick={requestClose}
            className="ml-auto text-12 text-accent hover:underline"
          >
            返回对话
          </button>
        </div>
        {isMobile ? (
          <div className="px-4 pb-3">
            <select
              aria-label="设置分区"
              value={tab}
              onChange={(event) => changeTab(event.target.value as Tab)}
              className="h-8 w-full rounded-md border border-line-strong bg-surface px-2 text-13 text-ink focus:outline-none"
            >
              {TAB_GROUPS.map((group) => (
                <optgroup key={group.label} label={group.label}>
                  {group.tabs.map((item) => (
                    <option key={item.key} value={item.key}>
                      {item.label}
                    </option>
                  ))}
                </optgroup>
              ))}
            </select>
          </div>
        ) : (
          <nav className="flex flex-col gap-3 px-2 pb-3" aria-label="设置分区">
            {TAB_GROUPS.map((group) => (
              <div key={group.label} className="flex flex-col gap-0.5">
                <span className="px-2.5 pb-0.5 text-11 font-medium text-ink-3">
                  {group.label}
                </span>
                {group.tabs.map((item) => (
                  <button
                    key={item.key}
                    type="button"
                    onClick={() => changeTab(item.key)}
                    aria-current={tab === item.key ? 'page' : undefined}
                    className={`flex h-8 w-full items-center rounded-[7px] px-2.5 text-13 ${
                      tab === item.key
                        ? 'bg-selected font-medium text-accent-strong'
                        : 'text-ink-2 hover:bg-surface'
                    }`}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
            ))}
          </nav>
        )}
      </aside>

      {/* 右内容：min-h-0 必须给——否则 min-height:auto 让这一列被内容撑高，
          内部 overflow-y-auto 的 clientHeight 跟着变成内容高度（可滚距离 0），
          iOS 上再被壳子的 overflow-hidden 一裁，底部信息就永远看不到。 */}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <div className="flex h-11 shrink-0 items-center gap-2 border-b border-line px-5">
          <h1 className="text-15 font-semibold text-ink">
            {TABS.find((item) => item.key === tab)?.label}
          </h1>
          {busy ? <span className="text-12 text-ink-3">保存中…</span> : null}
        </div>

        {/* 状态行：完整显示错误 / 提示，不截断；可手动关闭，窄屏同样可见 */}
        {notice || error ? (
          <div className="flex shrink-0 flex-col gap-1 border-b border-line bg-surface-2 px-5 py-2 text-12">
            {notice ? (
              <div role="status" className="flex items-start gap-2">
                <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-ok">
                  ✓ {notice}
                </span>
                <button
                  type="button"
                  aria-label="关闭提示"
                  title="关闭提示"
                  onClick={() => setNotice(null)}
                  className="flex h-6 w-6 shrink-0 items-center justify-center rounded text-ink-3 hover:bg-surface hover:text-ink"
                >
                  ✕
                </button>
              </div>
            ) : null}
            {error ? (
              <div role="alert" className="flex items-start gap-2">
                <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-bad">
                  {error}
                </span>
                <button
                  type="button"
                  aria-label="关闭错误提示"
                  title="关闭错误提示"
                  onClick={() => setError(null)}
                  className="flex h-6 w-6 shrink-0 items-center justify-center rounded text-ink-3 hover:bg-surface hover:text-ink"
                >
                  ✕
                </button>
              </div>
            ) : null}
          </div>
        ) : null}

        {/* data-settings-scroll：E2E 的稳定锚点（与 data-chat-scroll 同一约定） */}
        <div className="min-h-0 flex-1 overflow-y-auto" data-settings-scroll>
          {/* 手机端底部留 safe-area：设置页没有输入条兜底，最后一行否则会压到 home indicator 下 */}
          <div className="mx-auto flex w-full max-w-3xl flex-col gap-5 px-5 pt-5 pb-[max(1.25rem,env(safe-area-inset-bottom))]">
            {settingsQuery.isLoading ? <p className="text-13 text-ink-3">正在读取配置…</p> : null}
            {settingsQuery.isError ? (
              <p className="text-13 text-bad">读取配置失败：{settingsQuery.error.message}</p>
            ) : null}

            {tab === 'models' && vendors ? renderProvidersPage() : null}

            {visitedTabs.has('search') ? (
              <div className={tab === 'search' ? '' : 'hidden'}>
                <WebSearchSettings
                  busy={busy}
                  run={run}
                  describe={describe}
                  onDirtyChange={(value) =>
                    setChildDirty((current) =>
                      current.search === value ? current : { ...current, search: value },
                    )
                  }
                />
              </div>
            ) : null}

            {visitedTabs.has('pricing') ? (
              <div className={tab === 'pricing' ? '' : 'hidden'}>
                <PricingSettings
                  busy={busy}
                  run={run}
                  onDirtyChange={(value) =>
                    setChildDirty((current) =>
                      current.pricing === value ? current : { ...current, pricing: value },
                    )
                  }
                />
              </div>
            ) : null}

            {visitedTabs.has('tokens') ? (
              <div className={tab === 'tokens' ? '' : 'hidden'}>
                <WorkTokenSettings
                  onDirtyChange={(value) =>
                    setChildDirty((current) =>
                      current.tokens === value ? current : { ...current, tokens: value },
                    )
                  }
                />
              </div>
            ) : null}

            {tab === 'audit' ? <AuthzAuditSettings /> : null}

            {visitedTabs.has('mcp') ? (
              <div className={tab === 'mcp' ? '' : 'hidden'}>
                <McpSettings
                  busy={busy}
                  run={run}
                  onDirtyChange={(value) =>
                    setChildDirty((current) =>
                      current.mcp === value ? current : { ...current, mcp: value },
                    )
                  }
                />
              </div>
            ) : null}

            {tab === 'sandbox' ? (
              <section className="flex flex-col gap-3">
                <SectionHeader title="沙箱与 agent">
                  <Button
                    variant="primary"
                    size="sm"
                    disabled={busy}
                    onClick={() => {
                      if (!agentDraft) return
                      const lines = (text: string) =>
                        text
                          .split('\n')
                          .map((line) => line.trim())
                          .filter(Boolean)
                      const turnTokens = Number(agentDraft.maxTurnTokens || 0)
                      if (!Number.isInteger(turnTokens) || turnTokens < 0) {
                        setError('单轮 token 预算必须是 0（不限制）或正整数')
                        return
                      }
                      const turnCost = Number(agentDraft.maxTurnCost || 0)
                      if (!Number.isFinite(turnCost) || turnCost < 0) {
                        setError('单轮费用预算必须是 0（不限制）或正数')
                        return
                      }
                      const turnRounds = Number(agentDraft.maxTurnRounds || 0)
                      if (!Number.isInteger(turnRounds) || turnRounds < 0) {
                        setError('单轮轮次上限必须是 0（不限制）或正整数')
                        return
                      }
                      const detachedTokens = Number(agentDraft.detachedTurnTokens || 0)
                      if (!Number.isInteger(detachedTokens) || detachedTokens < 0) {
                        setError('掉线 token 预算必须是 0（不额外限制）或正整数')
                        return
                      }
                      const detachedCost = Number(agentDraft.detachedTurnCost || 0)
                      if (!Number.isFinite(detachedCost) || detachedCost < 0) {
                        setError('掉线费用预算必须是 0（不额外限制）或正数')
                        return
                      }
                      const settleMs = Number(agentDraft.autoResumeSettleMs || 0)
                      if (!Number.isInteger(settleMs) || settleMs < 0) {
                        setError('settle 毫秒必须是 0 或正整数')
                        return
                      }
                      const concurrency = Number(agentDraft.autoResumeConcurrency || 1)
                      if (!Number.isInteger(concurrency) || concurrency < 1) {
                        setError('续跑并发至少为 1')
                        return
                      }
                      const selectionLimit = Number(agentDraft.autoResumeSelectionLimit || 1)
                      if (!Number.isInteger(selectionLimit) || selectionLimit < 1) {
                        setError('恢复卡最多项数至少为 1')
                        return
                      }
                      // 后缀白名单不接受通配符：`*.md` 看着像生效其实不是。
                      const badExtension = lines(agentDraft.extensionsText).find((item) =>
                        /[*?[\]/\\]/.test(item),
                      )
                      if (badExtension) {
                        setError(`产出卡片后缀不能含通配符或路径分隔符：${badExtension}`)
                        return
                      }
                      const base = agentQuery.data
                      if (!base) return
                      void run(async () => {
                        const result = await api.putAgent({
                          ...base,
                          allowed_roots: lines(agentDraft.rootsText),
                          default_workspace: agentDraft.defaultWorkspace.trim(),
                          worktrees_root: agentDraft.worktreesRoot.trim(),
                          git_mirror: agentDraft.gitMirror.trim(),
                          max_turn_input_tokens: turnTokens,
                          max_turn_cost: turnCost,
                          max_turn_rounds: turnRounds,
                          detached_max_turn_input_tokens: detachedTokens,
                          detached_max_turn_cost: detachedCost,
                          allow_bash_sandbox: agentDraft.allowBash,
                          bash_sandbox: agentDraft.bashSandbox,
                          sandbox_network: agentDraft.sandboxNetwork,
                          skills_dirs: lines(agentDraft.skillsText),
                          graph_paths: lines(agentDraft.graphPathsText),
                          approval_mode: agentDraft.approvalMode,
                          auto_resume: agentDraft.autoResume,
                          auto_resume_unsettled: agentDraft.autoResumeUnsettled,
                          auto_resume_settle_ms: settleMs,
                          auto_resume_concurrency: concurrency,
                          auto_resume_selection_limit: selectionLimit,
                          auto_approve: lines(agentDraft.autoApproveText),
                          allow_project_relax: agentDraft.allowProjectRelax,
                          subagent_model: agentDraft.subagentModel.trim(),
                          // 后缀是白名单不是 glob：只按行拆、去空白，服务端补前导点并去重。
                          deliverable_extensions: lines(agentDraft.extensionsText),
                        })
                        await agentQuery.refetch()
                        return describe(result)
                      })
                    }}
                  >
                    保存 agent 配置
                  </Button>
                </SectionHeader>
                {agentQuery.isError ? (
                  <p className="text-13 text-bad">读取 agent 配置失败：{agentQuery.error.message}</p>
                ) : agentDraft && agentQuery.data ? (
                  <div className="flex flex-col gap-3 rounded-[var(--radius-card)] border border-line bg-surface p-3">
                    <div className="rounded-md border border-line bg-surface-2 p-2.5">
                      <div className="grid grid-cols-1 items-end gap-2 sm:grid-cols-2">
                        <div className="flex flex-col gap-1 text-12 text-ink-3">
                          <label htmlFor="subagent-model-select">子代理模型</label>
                          <select
                            id="subagent-model-select"
                            value={subagentModelIsCustom ? '__custom__' : agentDraft.subagentModel}
                            onChange={(event) => {
                              const value = event.target.value
                              if (value === '__custom__') {
                                setCustomSubagentModel(true)
                                return
                              }
                              setCustomSubagentModel(false)
                              setAgentDraft({ ...agentDraft, subagentModel: value })
                            }}
                            className="h-8 rounded-md border border-line-strong bg-surface px-2 text-13 text-ink focus:outline-none"
                          >
                            <option value="">
                              跟随模型路由默认
                              {settingsQuery.data?.routing?.default
                                ? `（${settingsQuery.data.routing.default}）`
                                : ''}
                            </option>
                            {subagentModelGroups.map((group) => (
                              <optgroup key={group.label} label={group.label}>
                                {group.options.map((option) => (
                                  <option key={option} value={option}>
                                    {option}
                                  </option>
                                ))}
                              </optgroup>
                            ))}
                            <option value="__custom__">自定义（手动输入）…</option>
                          </select>
                          {subagentModelIsCustom ? (
                            <input
                              aria-label="子代理模型（自定义）"
                              className={INPUT}
                              value={agentDraft.subagentModel}
                              placeholder="别名 / provider/model / 裸模型名"
                              onChange={(event) =>
                                setAgentDraft({ ...agentDraft, subagentModel: event.target.value })
                              }
                            />
                          ) : null}
                        </div>
                        <p className="text-11 leading-5 text-ink-3">
                          主 Agent 调用 <code>subagent</code> 且没有显式传 <code>model</code> 时使用。
                          下拉里可以直接选别名、<code>provider/model</code> 或裸模型名；留空 = 跟随模型路由默认
                          {settingsQuery.data?.routing?.default
                            ? `（${settingsQuery.data.routing.default}）`
                            : ''}
                          。目录里发现、但没写进 models.yaml 的型号选「自定义」手填。单次调用显式传的
                          <code>model</code> 仍然优先。
                        </p>
                      </div>
                      {subagentModelUnknown ? (
                        <p className="mt-1 text-11 text-warn">
                          这个标识不在当前模型注册表里；调用子代理时会按路由失败。请从候选里选，
                          或确认这是目录里能直接路由的型号。
                        </p>
                      ) : null}
                    </div>
                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                      <label className="flex flex-col gap-1 text-12 text-ink-3">
                        允许的目录
                        <textarea
                          rows={3}
                          value={agentDraft.rootsText}
                          onChange={(event) =>
                            setAgentDraft({ ...agentDraft, rootsText: event.target.value })
                          }
                          className="w-full rounded-md border border-line-strong bg-surface px-2 py-1 font-mono text-13 text-ink focus:outline-none"
                        />
                      </label>
                      <div className="flex flex-col gap-2">
                        <Field
                          label="默认工作区"
                          value={agentDraft.defaultWorkspace}
                          onChange={(value) => setAgentDraft({ ...agentDraft, defaultWorkspace: value })}
                        />
                        <Field
                          label="worktree 根"
                          value={agentDraft.worktreesRoot}
                          onChange={(value) => setAgentDraft({ ...agentDraft, worktreesRoot: value })}
                        />
                        <Field
                          label="GitHub 镜像（留空直连，如 https://gh-proxy.com）"
                          value={agentDraft.gitMirror}
                          onChange={(value) => setAgentDraft({ ...agentDraft, gitMirror: value })}
                        />
                      </div>
                    </div>
                    <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-2 lg:grid-cols-3">
                      <Field
                        label="单轮 token 预算（0 = 不限制；默认 22M）"
                        type="number"
                        min={0}
                        value={agentDraft.maxTurnTokens}
                        onChange={(value) =>
                          setAgentDraft({ ...agentDraft, maxTurnTokens: value })
                        }
                      />
                      <Field
                        label="单轮费用预算（0 = 不限制）"
                        type="number"
                        min={0}
                        step="0.01"
                        value={agentDraft.maxTurnCost}
                        onChange={(value) => setAgentDraft({ ...agentDraft, maxTurnCost: value })}
                      />
                      <Field
                        label="单轮轮次上限（0 = 不限制；建议 300）"
                        type="number"
                        min={0}
                        step="1"
                        value={agentDraft.maxTurnRounds}
                        onChange={(value) =>
                          setAgentDraft({ ...agentDraft, maxTurnRounds: value })
                        }
                      />
                      <Field
                        label="掉线 token 预算（0 = 不额外限制）"
                        type="number"
                        min={0}
                        value={agentDraft.detachedTurnTokens}
                        onChange={(value) =>
                          setAgentDraft({ ...agentDraft, detachedTurnTokens: value })
                        }
                      />
                      <Field
                        label="掉线费用预算（0 = 不额外限制）"
                        type="number"
                        min={0}
                        step="0.01"
                        value={agentDraft.detachedTurnCost}
                        onChange={(value) =>
                          setAgentDraft({ ...agentDraft, detachedTurnCost: value })
                        }
                      />
                      <label className="flex h-8 items-center gap-2 text-13 text-ink-2">
                        <input
                          type="checkbox"
                          checked={agentDraft.allowBash}
                          onChange={(event) =>
                            setAgentDraft({ ...agentDraft, allowBash: event.target.checked })
                          }
                        />
                        启用 bash
                      </label>
                      <label
                        className="flex h-8 items-center gap-2 text-13 text-ink-2"
                        title="对齐 DSH：沙箱只管文件效果。关闭后沙箱内 bash 无外网，将无法安装依赖或访问 Web。"
                      >
                        <input
                          type="checkbox"
                          checked={agentDraft.sandboxNetwork}
                          onChange={(event) =>
                            setAgentDraft({ ...agentDraft, sandboxNetwork: event.target.checked })
                          }
                        />
                        沙箱允许出网
                      </label>
                      <label className="flex flex-col gap-1 text-12 text-ink-3">
                        Linux 沙箱
                        <select
                          value={agentDraft.bashSandbox}
                          onChange={(event) =>
                            setAgentDraft({
                              ...agentDraft,
                              bashSandbox: event.target.value as 'auto' | 'bwrap' | 'none',
                            })
                          }
                          className="h-8 rounded-md border border-line-strong bg-surface px-2 text-13 text-ink focus:outline-none"
                        >
                          <option value="auto">自动（bwrap）</option>
                          <option value="bwrap">强制 bwrap</option>
                          <option value="none">不套沙箱</option>
                        </select>
                      </label>
                    </div>
                    <label className="flex flex-col gap-1 text-12 text-ink-3">
                      额外技能目录
                      <textarea
                        rows={2}
                        value={agentDraft.skillsText}
                        onChange={(event) => setAgentDraft({ ...agentDraft, skillsText: event.target.value })}
                        className="w-full rounded-md border border-line-strong bg-surface px-2 py-1 font-mono text-13 text-ink focus:outline-none"
                      />
                    </label>
                    <label className="flex flex-col gap-1 text-12 text-ink-3">
                      图模型资产路径（目录或 glob，一行一个）
                      <textarea
                        rows={2}
                        value={agentDraft.graphPathsText}
                        placeholder="examples/graphs"
                        onChange={(event) =>
                          setAgentDraft({ ...agentDraft, graphPathsText: event.target.value })
                        }
                        className="w-full rounded-md border border-line-strong bg-surface px-2 py-1 font-mono text-13 text-ink focus:outline-none"
                      />
                    </label>
                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                      <label className="flex flex-col gap-1 text-12 text-ink-3">
                        工具审批模式
                        <select
                          value={agentDraft.approvalMode}
                          onChange={(event) =>
                            setAgentDraft({
                              ...agentDraft,
                              approvalMode: event.target.value as
                                | 'manual'
                                | 'auto'
                                | 'partition'
                                | 'always',
                            })
                          }
                          className="h-8 rounded-md border border-line-strong bg-surface px-2 text-13 text-ink focus:outline-none"
                        >
                          <option value="manual">manual（逐次审批）</option>
                          <option value="auto">auto（全放行）</option>
                          <option value="partition">partition（白名单放行）</option>
                          <option value="always">always（全问）</option>
                        </select>
                      </label>
                      <label className="flex items-center gap-2 pt-5 text-13 text-ink">
                        <input
                          type="checkbox"
                          checked={agentDraft.allowProjectRelax}
                          onChange={(event) =>
                            setAgentDraft({
                              ...agentDraft,
                              allowProjectRelax: event.target.checked,
                            })
                          }
                          className="h-4 w-4 accent-[var(--ade-accent)]"
                        />
                        允许项目放宽沙箱边界
                      </label>
                      <label className="flex flex-col gap-1 text-12 text-ink-3 sm:col-span-2">
                        产出卡片后缀（每行一个；留空 = 不过滤）
                        <textarea
                          rows={4}
                          aria-label="产出卡片后缀"
                          value={agentDraft.extensionsText}
                          onChange={(event) =>
                            setAgentDraft({ ...agentDraft, extensionsText: event.target.value })
                          }
                          placeholder={'.md\n.html\n.docx'}
                          className="w-full rounded-md border border-line-strong bg-surface px-2 py-1 font-mono text-13 text-ink focus:outline-none"
                        />
                        <span className="text-11 text-ink-3">
                          每轮正文后面的「本轮产出」只列这些后缀的文件；写 `.md` 或 `md`
                          都行，留空则工具真实落盘的文件全列。
                        </span>
                      </label>
                      <label className="flex flex-col gap-1 text-12 text-ink-3">
                        重启续跑
                        <select
                          value={agentDraft.autoResume}
                          onChange={(event) =>
                            setAgentDraft({
                              ...agentDraft,
                              autoResume: event.target.value as 'off' | 'ask' | 'resume',
                            })
                          }
                          className="h-8 rounded-md border border-line-strong bg-surface px-2 text-13 text-ink focus:outline-none"
                        >
                          <option value="ask">ask（默认，等用户继续）</option>
                          <option value="resume">resume（自动排续跑消息）</option>
                          <option value="off">off（只对账）</option>
                        </select>
                      </label>
                      <label className="flex flex-col gap-1 text-12 text-ink-3">
                        崩溃循环策略（上一进程未 settle）
                        <select
                          value={agentDraft.autoResumeUnsettled}
                          onChange={(event) =>
                            setAgentDraft({
                              ...agentDraft,
                              autoResumeUnsettled: event.target.value as
                                | 'off'
                                | 'ask'
                                | 'resume',
                            })
                          }
                          className="h-8 rounded-md border border-line-strong bg-surface px-2 text-13 text-ink focus:outline-none"
                        >
                          <option value="ask">ask（默认，弹恢复卡）</option>
                          <option value="resume">resume（自动续跑）</option>
                          <option value="off">off（只清理 marker）</option>
                        </select>
                      </label>
                      <Field
                        label="settle 毫秒（0 = 立即算稳定）"
                        type="number"
                        min={0}
                        value={agentDraft.autoResumeSettleMs}
                        onChange={(value) =>
                          setAgentDraft({ ...agentDraft, autoResumeSettleMs: value })
                        }
                      />
                      <Field
                        label="续跑并发（至少 1）"
                        type="number"
                        min={1}
                        value={agentDraft.autoResumeConcurrency}
                        onChange={(value) =>
                          setAgentDraft({ ...agentDraft, autoResumeConcurrency: value })
                        }
                      />
                      <Field
                        label="恢复卡最多显示（至少 1）"
                        type="number"
                        min={1}
                        value={agentDraft.autoResumeSelectionLimit}
                        onChange={(value) =>
                          setAgentDraft({ ...agentDraft, autoResumeSelectionLimit: value })
                        }
                      />
                      <label className="flex flex-col gap-1 text-12 text-ink-3">
                        partition 白名单（工具名，支持 mcp__* 通配）
                        <textarea
                          rows={3}
                          value={agentDraft.autoApproveText}
                          placeholder={'read_text_file\nmcp__jira__*'}
                          onChange={(event) =>
                            setAgentDraft({ ...agentDraft, autoApproveText: event.target.value })
                          }
                          className="w-full rounded-md border border-line-strong bg-surface px-2 py-1 font-mono text-13 text-ink focus:outline-none"
                        />
                      </label>
                    </div>
                  </div>
                ) : (
                  <p className="text-13 text-ink-3">读取中…</p>
                )}
              </section>
            ) : null}

            {tab === 'skills' ? (
              <section className="flex flex-col gap-2">
                <SectionHeader
                  title="技能"
                  hint={
                    skillsQuery.data && !skillsQuery.data.available
                      ? 'skills 插件未启用'
                      : 'SKILL.md · 目录注入 + 按需加载'
                  }
                >
                  {skillsQuery.data?.available ? (
                    <>
                      <input
                        ref={skillFileRef}
                        type="file"
                        accept=".zip,.md"
                        className="hidden"
                        data-testid="skill-upload-input"
                        onChange={(event) => {
                          const file = event.target.files?.[0]
                          // 清空 value：同一个文件再选一次也要触发 change
                          event.target.value = ''
                          if (file) uploadSkill(file)
                        }}
                      />
                      <label className="flex items-center gap-1.5 text-12 text-ink-3">
                        <input
                          type="checkbox"
                          checked={skillOverwrite}
                          onChange={(event) => setSkillOverwrite(event.target.checked)}
                          className="h-3.5 w-3.5 accent-[var(--ade-accent)]"
                        />
                        覆盖同名
                      </label>
                      <Button
                        size="sm"
                        variant="primary"
                        disabled={busy}
                        onClick={() => skillFileRef.current?.click()}
                      >
                        上传技能
                      </Button>
                    </>
                  ) : null}
                </SectionHeader>
                {skillsQuery.isError ? (
                  <p className="text-13 text-bad">读取技能失败：{skillsQuery.error.message}</p>
                ) : null}
                <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
                  {(skillsQuery.data?.items ?? []).map((skill) => (
                    <ListRow
                      key={skill.name}
                      title={
                        <span>
                          <span className="font-medium">{skill.name}</span>
                          <span className="ml-2 text-ink-3">{skill.description}</span>
                        </span>
                      }
                      meta={`${skill.source}${skill.license ? ` · ${skill.license}` : ''}`}
                      actions={
                        <>
                          <Button
                            variant={skill.enabled ? 'secondary' : 'ghost'}
                            size="sm"
                            aria-pressed={skill.enabled}
                            disabled={busy}
                            onClick={async () => {
                              try {
                                await api.setSkillEnabled(skill.name, !skill.enabled)
                                await skillsQuery.refetch()
                              } catch (err) {
                                setError(err instanceof Error ? err.message : '切换技能失败')
                              }
                            }}
                          >
                            {skill.enabled ? '已启用' : '已停用'}
                          </Button>
                          {skill.removable ? (
                            <Button
                              variant="ghost"
                              size="sm"
                              disabled={busy}
                              // 可访问名带技能名：页面上「删除」不止一处，只写两个字无法定位
                              aria-label={`删除技能 ${skill.name}`}
                              title={`删除 ${skill.path}`}
                              onClick={() =>
                                run(async () => {
                                  await api.deleteSkill(skill.name)
                                  await skillsQuery.refetch()
                                  return `技能 ${skill.name} 已删除`
                                })
                              }
                            >
                              删除
                            </Button>
                          ) : null}
                        </>
                      }
                    />
                  ))}
                  {skillsQuery.data && skillsQuery.data.items.length === 0 ? (
                    <p className="px-3 py-2 text-13 text-ink-3">
                      没有发现技能。上传 .zip 或 SKILL.md，或放到 ~/.ade/skills、工作区 .ade/skills 下。
                    </p>
                  ) : null}
                </div>
                <p className="text-12 text-ink-3">
                  上传的技能装到{' '}
                  <span className="font-mono">{skillsQuery.data?.upload_dir || '~/.ade/skills'}</span>
                  ：.zip 里可以是 <span className="font-mono">&lt;name&gt;/SKILL.md</span>
                  （可多个），也可以直接给单个 SKILL.md。工作区与自带技能只读，不能删除。
                </p>
              </section>
            ) : null}

            {tab === 'appearance' ? (
              <section className="flex flex-col gap-3">
                <SectionHeader title="外观" />
                <div className="flex flex-wrap items-center gap-2">
                  {(
                    [
                      ['system', '跟随系统'],
                      ['light', '浅色'],
                      ['dark', '深色'],
                    ] as const
                  ).map(([mode, label]) => (
                    <Button
                      key={mode}
                      variant={themeMode === mode ? 'primary' : 'secondary'}
                      onClick={() => setThemeMode(mode)}
                      aria-pressed={themeMode === mode}
                    >
                      {label}
                    </Button>
                  ))}
                </div>
              </section>
            ) : null}

            {tab === 'advanced' ? (
              <section className="flex flex-col gap-4">
                <div className="flex flex-col gap-2">
                  <SectionHeader title="配置原文" />
                  <div className="flex flex-wrap items-center gap-2">
                    <Button size="sm" onClick={() => void toggleRaw('config')}>
                      {rawOpen === 'config' ? '收起 portico.yaml' : '看 portico.yaml 原文'}
                    </Button>
                    <Button size="sm" onClick={() => void toggleRaw('models')}>
                      {rawOpen === 'models' ? '收起 models.yaml' : '看 models.yaml 原文'}
                    </Button>
                    <Button size="sm" onClick={() => void toggleRaw('budgets')}>
                      {rawOpen === 'budgets' ? '收起 budgets.yaml' : '看 budgets.yaml 原文'}
                    </Button>
                  </div>
                  {rawError ? <p className="text-13 text-bad">读取原文失败：{rawError}</p> : null}
                  {rawOpen && raw ? (
                    <pre className="max-h-[24rem] overflow-auto rounded-[var(--radius-card)] border border-line bg-[#16181d] p-3 text-12 leading-relaxed text-[#e6e8ec]">
                      {raw.exists ? raw.text : '（这个文件还不存在）'}
                    </pre>
                  ) : null}
                </div>

                <div className="flex items-center justify-between rounded-[var(--radius-card)] border border-line bg-surface px-3 py-2">
                  <span className="text-13 text-ink-2">登录会话</span>
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => {
                      void api.logout().then(() => window.location.reload())
                    }}
                  >
                    退出登录
                  </Button>
                </div>

                <div className="flex flex-col gap-2">
                  <SectionHeader title="密钥">
                  </SectionHeader>
                  <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
                    {(snapshot?.secrets ?? []).map((secret) => (
                      <ListRow
                        key={secret.name}
                        title={<span className="font-mono">{secret.name}</span>}
                        meta={secret.configured ? '已配置' : '未配置'}
                        actions={
                          <Button
                            variant="danger"
                            size="sm"
                            disabled={busy}
                            onClick={() => run(async () => describe(await api.deleteSecret(secret.name)))}
                          >
                            删除
                          </Button>
                        }
                      />
                    ))}
                    {(snapshot?.secrets ?? []).length === 0 ? (
                      <p className="px-3 py-2 text-13 text-ink-3">还没有配置任何密钥。</p>
                    ) : null}
                    <div className="grid grid-cols-1 gap-2 border-t border-line bg-surface-2 px-3 py-3 sm:grid-cols-[1fr_1.4fr_auto]">
                      <Field label="密钥名" value={secretName} onChange={setSecretName} placeholder="ZHIPU_API_KEY" />
                      <Field
                        label="密钥值"
                        value={secretValue}
                        onChange={setSecretValue}
                        type="password"
                      />
                      <div className="flex items-end">
                        <Button
                          variant="primary"
                          size="sm"
                          disabled={busy || !secretName.trim() || !secretValue}
                          onClick={() =>
                            run(async () => {
                              const result = await api.putSecret(secretName.trim(), secretValue)
                              setSecretValue('')
                              return describe(result)
                            })
                          }
                        >
                          写入
                        </Button>
                      </div>
                    </div>
                  </div>
                </div>
              </section>
            ) : null}
          </div>
        </div>
      </div>
    </div>
  )
}

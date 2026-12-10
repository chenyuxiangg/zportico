/**
 * 设置页（v3，参考 DSH 的 Models 页层次）：
 *
 *   设置
 *   ├─ 模型            ← 服务商列表 + 单张编辑器卡片；路由别名单独一页
 *   ├─ 沙箱与 agent
 *   ├─ 技能
 *   ├─ 外观
 *   └─ 高级（原文预览 + 密钥兜底管理）
 *
 * 服务商卡片以 API key 为主字段（只写不回显），模型列表与「自定义设置」折叠在卡内；
 * 同一时间只打开一张编辑器卡片。所有写入仍走网关的唯一写入器。
 */

import { useEffect, useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '../../api/client'
import type { DeploymentSetting, SettingsRaw, SettingsWriteResponse, VendorSetting } from '../../api/types'
import { useThemeStore } from '../../lib/theme'
import { Button } from '../../components/Button'
import { ChevronIcon } from '../../components/icons'
import {
  PRIORITY_MAX,
  PRIORITY_MIN,
  aliasNames,
  draftsFromSnapshot,
  emptyVendorDraft,
  findPriorityProblem,
  modelsPayload,
  vendorsPayload,
  type VendorDraft,
} from './settingsDraft'

type Tab = 'models' | 'sandbox' | 'skills' | 'appearance' | 'advanced'
type ModelTab = 'providers' | 'routing'

const TABS: { key: Tab; label: string }[] = [
  { key: 'models', label: '模型' },
  { key: 'sandbox', label: '沙箱与 agent' },
  { key: 'skills', label: '技能' },
  { key: 'appearance', label: '外观' },
  { key: 'advanced', label: '高级' },
]

const INPUT =
  'w-full rounded-md border border-line-strong bg-surface px-2 py-1 text-13 text-ink placeholder:text-ink-3 focus:border-accent focus:outline-none'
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
  readOnly,
}: FieldProps) {
  return (
    <label className="flex flex-col gap-1 text-[11px] text-ink-3">
      {label}
      <input
        className={INPUT}
        type={type}
        value={value}
        placeholder={placeholder}
        list={list}
        min={min}
        max={max}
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
}

interface AliasEditorState {
  alias: string
  /** 是否是本次新加的别名（保存前允许改名字）。 */
  isNew: boolean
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
        <span className="truncate text-[11px] text-ink-3" title={hint}>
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
          <span className="hidden min-w-0 max-w-[46%] truncate text-[11px] text-ink-3 sm:block">{meta}</span>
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
  const [modelTab, setModelTab] = useState<ModelTab>('providers')
  const [vendors, setVendors] = useState<VendorDraft[] | null>(null)
  const [models, setModels] = useState<Record<string, DeploymentSetting[]> | null>(null)
  const [defaultAlias, setDefaultAlias] = useState('')
  const [newAlias, setNewAlias] = useState('')
  const [expandedAlias, setExpandedAlias] = useState<AliasEditorState | null>(null)
  const [providerEditor, setProviderEditor] = useState<ProviderEditorState | null>(null)
  const [confirmDelete, setConfirmDelete] = useState<number | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [rawOpen, setRawOpen] = useState<'config' | 'models' | null>(null)
  const [raw, setRaw] = useState<SettingsRaw | null>(null)
  const [rawError, setRawError] = useState<string | null>(null)
  const [secretName, setSecretName] = useState('')
  const [secretValue, setSecretValue] = useState('')
  const [agentDraft, setAgentDraft] = useState<null | {
    rootsText: string
    defaultWorkspace: string
    worktreesRoot: string
    maxRounds: string
    allowBash: boolean
    skillsText: string
    gateText: string
  }>(null)

  const snapshot = settingsQuery.data

  // 快照第一次到达时把草稿填上；之后以用户编辑为准，不被轮询覆盖
  useEffect(() => {
    if (!settingsQuery.data || vendors !== null) return
    const drafts = draftsFromSnapshot(settingsQuery.data)
    setVendors(drafts.vendors)
    setModels(drafts.models)
    setDefaultAlias(drafts.defaultAlias)
  }, [settingsQuery.data, vendors])

  useEffect(() => {
    if (!agentQuery.data || agentDraft !== null) return
    const agent = agentQuery.data
    setAgentDraft({
      rootsText: agent.allowed_roots.join('\n'),
      defaultWorkspace: agent.default_workspace,
      worktreesRoot: agent.worktrees_root,
      maxRounds: String(agent.max_rounds),
      allowBash: agent.allow_bash_sandbox,
      skillsText: agent.skills_dirs.join('\n'),
      gateText: agent.quality_gate_commands.map((item) => `${item.name}: ${item.command}`).join('\n'),
    })
  }, [agentQuery.data, agentDraft])

  const refresh = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['settings'] }),
      queryClient.invalidateQueries({ queryKey: ['models'] }),
      queryClient.invalidateQueries({ queryKey: ['catalog'] }),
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

  const toggleRaw = async (file: 'config' | 'models') => {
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
    setProviderEditor({ index, draft, secretValue: '', removeSecret: false, advancedOpen: false })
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
    const extra = draft.extra_models
      .split(',')
      .map((item) => item.trim())
      .filter(Boolean)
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

  // ---------- 别名 ----------

  const updateDeployment = (alias: string, index: number, patch: Partial<DeploymentSetting>) =>
    setModels((current) => ({
      ...(current ?? {}),
      [alias]: (current?.[alias] ?? []).map((item, i) => (i === index ? { ...item, ...patch } : item)),
    }))

  const saveModels = () => {
    if (!models) return
    const problem = findPriorityProblem(models)
    if (problem) {
      setError(problem)
      setNotice(null)
      return
    }
    const payload = modelsPayload(models)
    void (async () => {
      const ok = await run(async () =>
        describe(await api.putModels(payload, { default: defaultAlias || null })),
      )
      if (ok) setExpandedAlias(null)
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
    const { draft, index } = providerEditor
    const saved = providerSaved(draft.provider)
    const discovered = catalogModels(draft.provider)
    const extraRows = draft.extra_models
      .split(',')
      .map((item) => item.trim())
      .filter(Boolean)
    const refMatch = /^\$\{secret:([A-Za-z_][A-Za-z0-9_]*)\}$/.exec(draft.key.trim())
    const secretName = refMatch ? refMatch[1] : secretNameFor(draft.provider)
    return (
      <div className="flex flex-col gap-4 rounded-[var(--radius-card)] border border-line bg-surface p-4 shadow-card">
        <div className="flex items-center gap-2">
          <h3 className="text-15 font-semibold text-ink">
            {index === null ? '添加模型服务商' : `编辑 ${draft.name || draft.provider}`}
          </h3>
          <span className="text-[11px] text-ink-3">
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
        <label className="flex flex-col gap-1 text-[11px] text-ink-3">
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
          <span className="text-[11px] text-ink-3">
            保存为 <code>{secretName}</code>，服务商引用{' '}
            <code>{'${secret:' + secretName + '}'}</code>
            {saved ? (
              <span className={saved.key_configured ? 'text-ok' : 'text-warn'}>
                {' · '}
                {saved.key_configured ? '当前密钥已配置' : '当前引用未配置'}
              </span>
            ) : null}
          </span>
          {saved ? (
            <label className="flex items-center gap-2 text-[11px] text-ink-3">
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
            <span className="text-[11px] text-ink-3">
              目录发现 {discovered.length} 个 · 自定义 {extraRows.length} 个
            </span>
            <button
              type="button"
              className="ml-auto text-[11px] text-accent hover:underline"
              onClick={() =>
                patchProviderDraft({ extra_models: [...extraRows, ''].join(', ') })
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
                    placeholder="模型 id，如 glm-4.7"
                    onChange={(event) => {
                      const next = [...extraRows]
                      next[modelIndex] = event.target.value
                      patchProviderDraft({ extra_models: next.join(', ') })
                    }}
                    className={MONO_INPUT}
                  />
                  <Button
                    variant="ghost"
                    size="sm"
                    aria-label="删除这个模型"
                    onClick={() =>
                      patchProviderDraft({
                        extra_models: extraRows.filter((_, i) => i !== modelIndex).join(', '),
                      })
                    }
                  >
                    ✕
                  </Button>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-[11px] text-ink-3">
              没有自定义模型；目录发现的型号会自动出现在模型选择器里。
            </p>
          )}
          {discovered.length ? (
            <p className="truncate text-[11px] text-ink-3" title={discovered.map((m) => m.id).join('、')}>
              目录：{discovered.slice(0, 8).map((m) => m.id).join('、')}
              {discovered.length > 8 ? ' …' : ''}
            </p>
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
            <span className="text-[11px] text-ink-3">base_url · models_url · 备注 · key 引用</span>
            <ChevronIcon
              className={`ml-auto h-3.5 w-3.5 text-ink-3 transition-transform duration-150 ${
                providerEditor.advancedOpen ? 'rotate-180' : ''
              }`}
            />
          </button>
          {providerEditor.advancedOpen ? (
            <div className="grid grid-cols-1 gap-3 border-t border-line bg-surface-2 px-3 py-3 sm:grid-cols-2">
              <Field
                label="provider（LiteLLM 认的名字，保存后固定）"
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
                label="models_url（留空取 base_url/models）"
                value={draft.models_url}
                onChange={(value) => patchProviderDraft({ models_url: value })}
              />
              <Field
                label="备注"
                value={draft.note}
                onChange={(value) => patchProviderDraft({ note: value })}
              />
              <Field
                label="key 引用（高级；一般由上面的 API Key 自动生成）"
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
      <SectionHeader title="模型服务商" hint={snapshot?.config_path}>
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
                  <span className="shrink-0 rounded bg-accent-soft px-1 py-px text-[10px] text-accent">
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
      <p className="text-[11px] text-ink-3">
        同一时间只打开一张编辑器卡片；保存会写入 portico.yaml 与 secrets.yaml（密钥 0600、不回显）。
      </p>
    </section>
  )

  const renderRoutingPage = () => (
    <section className="flex flex-col gap-3">
      <SectionHeader title="路由别名" hint={snapshot?.models_path}>
        <label className="flex items-center gap-1.5 text-[11px] text-ink-3">
          默认
          <select
            className="h-7 rounded-[6px] border border-line-strong bg-surface px-1.5 text-13 text-ink focus:border-accent focus:outline-none"
            value={defaultAlias}
            onChange={(event) => setDefaultAlias(event.target.value)}
          >
            <option value="">（不设）</option>
            {aliasNames(models ?? {}).map((alias) => (
              <option key={alias} value={alias}>
                {alias}
              </option>
            ))}
          </select>
        </label>
        <Button variant="primary" size="sm" disabled={busy} onClick={saveModels}>
          保存别名与路由
        </Button>
      </SectionHeader>

      {expandedAlias ? (
        <div className="flex flex-col gap-3 rounded-[var(--radius-card)] border border-line bg-surface p-4 shadow-card">
          <div className="flex items-center gap-2">
            <h3 className="text-15 font-semibold text-ink">
              {expandedAlias.isNew ? '添加别名' : `编辑别名 ${expandedAlias.alias}`}
            </h3>
            <div className="ml-auto flex items-center gap-2">
              <Button size="sm" onClick={() => setExpandedAlias(null)} disabled={busy}>
                取消
              </Button>
              <Button variant="primary" size="sm" onClick={saveModels} disabled={busy}>
                保存
              </Button>
            </div>
          </div>
          {(models?.[expandedAlias.alias] ?? []).map((deployment, index) => (
            <div key={index} className="grid grid-cols-1 items-end gap-2 sm:grid-cols-[1fr_1fr_90px_1.4fr_auto]">
              <Field
                label="provider"
                value={deployment.provider}
                onChange={(value) => updateDeployment(expandedAlias.alias, index, { provider: value })}
              />
              <Field
                label="model"
                value={deployment.model}
                onChange={(value) => updateDeployment(expandedAlias.alias, index, { model: value })}
              />
              <Field
                label={`priority ${PRIORITY_MIN}–${PRIORITY_MAX}`}
                type="number"
                min={PRIORITY_MIN}
                max={PRIORITY_MAX}
                value={String(deployment.priority ?? 100)}
                onChange={(value) =>
                  updateDeployment(expandedAlias.alias, index, {
                    priority: value.trim() === '' ? 100 : Number(value),
                  })
                }
              />
              <Field
                label="base_url（可空）"
                value={deployment.base_url ?? ''}
                onChange={(value) => updateDeployment(expandedAlias.alias, index, { base_url: value || null })}
              />
              <Button
                variant="ghost"
                size="sm"
                aria-label="删除这个部署"
                onClick={() =>
                  setModels((current) => ({
                    ...(current ?? {}),
                    [expandedAlias.alias]: (current?.[expandedAlias.alias] ?? []).filter((_, i) => i !== index),
                  }))
                }
              >
                ✕
              </Button>
            </div>
          ))}
          <div className="flex items-center gap-2">
            <Button
              size="sm"
              onClick={() =>
                setModels((current) => ({
                  ...(current ?? {}),
                  [expandedAlias.alias]: [
                    ...(current?.[expandedAlias.alias] ?? []),
                    { provider: '', model: '', priority: 100 },
                  ],
                }))
              }
            >
              ＋ 添加部署
            </Button>
            <Button
              variant="danger"
              size="sm"
              onClick={() => {
                setModels((current) => {
                  const next = { ...(current ?? {}) }
                  delete next[expandedAlias.alias]
                  return next
                })
                if (defaultAlias === expandedAlias.alias) setDefaultAlias('')
                setExpandedAlias(null)
              }}
            >
              删除别名
            </Button>
          </div>
        </div>
      ) : null}

      <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
        {aliasNames(models ?? {}).map((alias) => {
          const deployments = models?.[alias] ?? []
          return (
            <ListRow
              key={alias}
              title={<span className="font-mono">{alias}</span>}
              meta={
                deployments.length
                  ? deployments
                      .slice(0, 2)
                      .map((item) => `${item.provider}/${item.model}`)
                      .join(' · ') + (deployments.length > 2 ? ` · +${deployments.length - 2}` : '')
                  : '没有部署'
              }
              badges={
                defaultAlias === alias ? (
                  <span className="shrink-0 rounded bg-accent-soft px-1 py-px text-[10px] text-accent">
                    默认
                  </span>
                ) : null
              }
              onClick={() => setExpandedAlias({ alias, isNew: false })}
              actions={
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => setExpandedAlias({ alias, isNew: false })}
                >
                  编辑
                </Button>
              }
            />
          )
        })}
        <div className="flex items-center gap-2 px-2.5 py-2">
          <input
            value={newAlias}
            onChange={(event) => setNewAlias(event.target.value)}
            placeholder="新别名，如 smart"
            aria-label="新别名"
            className="h-7 w-40 rounded-[6px] border border-line-strong bg-surface px-2 text-13 text-ink placeholder:text-ink-3 focus:border-accent focus:outline-none"
          />
          <Button
            size="sm"
            onClick={() => {
              const name = newAlias.trim()
              if (!name) return
              setModels((current) => ({ ...(current ?? {}), [name]: [] }))
              setExpandedAlias({ alias: name, isNew: true })
              setNewAlias('')
            }}
          >
            ＋ 添加别名
          </Button>
        </div>
      </div>
    </section>
  )

  return (
    <div className="flex h-full min-h-0">
      {/* 左导航 */}
      <aside className="flex w-[200px] shrink-0 flex-col border-r border-line bg-surface-2">
        <div className="flex items-center gap-2 px-4 pb-2 pt-4">
          <span className="text-15 font-semibold text-ink">设置</span>
          <button
            type="button"
            onClick={onClose}
            className="ml-auto text-[11px] text-accent hover:underline"
          >
            返回对话
          </button>
        </div>
        <nav className="flex flex-col gap-0.5 px-2" aria-label="设置分区">
          {TABS.map((item) => (
            <button
              key={item.key}
              type="button"
              onClick={() => setTab(item.key)}
              aria-current={tab === item.key ? 'page' : undefined}
              className={`flex h-8 items-center rounded-[7px] px-2.5 text-13 ${
                tab === item.key
                  ? 'bg-selected font-medium text-accent-strong'
                  : 'text-ink-2 hover:bg-surface'
              }`}
            >
              {item.label}
            </button>
          ))}
        </nav>
        <p className="mt-auto px-4 py-3 text-[10.5px] leading-relaxed text-ink-3">
          写入器：配置落盘前会复核；密钥 0600、只写不回显。
        </p>
      </aside>

      {/* 右内容 */}
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="flex h-11 shrink-0 items-center gap-2 border-b border-line px-5">
          <h1 className="text-15 font-semibold text-ink">
            {TABS.find((item) => item.key === tab)?.label}
          </h1>
          {busy ? <span className="text-[11px] text-ink-3">保存中…</span> : null}
          {notice ? (
            <span role="status" className="min-w-0 truncate text-[11px] text-ok" title={notice}>
              ✓ {notice}
            </span>
          ) : null}
          {error ? (
            <span role="alert" className="min-w-0 truncate text-[11px] text-bad" title={error}>
              {error}
            </span>
          ) : null}
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto">
          <div className="mx-auto flex w-full max-w-3xl flex-col gap-5 px-5 py-5">
            {settingsQuery.isLoading ? <p className="text-13 text-ink-3">正在读取配置…</p> : null}
            {settingsQuery.isError ? (
              <p className="text-13 text-bad">读取配置失败：{settingsQuery.error.message}</p>
            ) : null}

            {tab === 'models' ? (
              <>
                <div className="flex items-center gap-1 border-b border-line">
                  {(
                    [
                      ['providers', '模型服务商'],
                      ['routing', '路由别名'],
                    ] as const
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setModelTab(key)}
                      aria-current={modelTab === key ? 'page' : undefined}
                      className={`-mb-px border-b-2 px-2.5 pb-1.5 text-13 ${
                        modelTab === key
                          ? 'border-accent font-medium text-ink'
                          : 'border-transparent text-ink-3 hover:text-ink'
                      }`}
                    >
                      {label}
                    </button>
                  ))}
                </div>
                {vendors && models
                  ? modelTab === 'providers'
                    ? renderProvidersPage()
                    : renderRoutingPage()
                  : null}
              </>
            ) : null}

            {tab === 'sandbox' ? (
              <section className="flex flex-col gap-3">
                <SectionHeader title="沙箱与 agent" hint="写入 portico.yaml（.bak 保留）">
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
                      const gate: { name: string; command: string }[] = []
                      for (const line of lines(agentDraft.gateText)) {
                        const index = line.indexOf(':')
                        if (index <= 0 || !line.slice(index + 1).trim()) {
                          setError(`质量门命令格式应为 name: command：${line}`)
                          return
                        }
                        gate.push({
                          name: line.slice(0, index).trim(),
                          command: line.slice(index + 1).trim(),
                        })
                      }
                      const rounds = Number(agentDraft.maxRounds)
                      if (!Number.isInteger(rounds) || rounds < 1 || rounds > 100) {
                        setError('工具循环上限必须是 1–100 的整数')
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
                          max_rounds: rounds,
                          allow_bash_sandbox: agentDraft.allowBash,
                          skills_dirs: lines(agentDraft.skillsText),
                          quality_gate_commands: gate,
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
                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                      <label className="flex flex-col gap-1 text-[11px] text-ink-3">
                        允许的目录（每行一个，必须存在）
                        <textarea
                          rows={3}
                          value={agentDraft.rootsText}
                          onChange={(event) =>
                            setAgentDraft({ ...agentDraft, rootsText: event.target.value })
                          }
                          className="w-full rounded-md border border-line-strong bg-surface px-2 py-1 font-mono text-13 text-ink focus:border-accent focus:outline-none"
                        />
                      </label>
                      <div className="flex flex-col gap-2">
                        <Field
                          label="默认工作区（须在允许目录内）"
                          value={agentDraft.defaultWorkspace}
                          onChange={(value) => setAgentDraft({ ...agentDraft, defaultWorkspace: value })}
                        />
                        <Field
                          label="worktree 根（仓库内相对路径）"
                          value={agentDraft.worktreesRoot}
                          onChange={(value) => setAgentDraft({ ...agentDraft, worktreesRoot: value })}
                        />
                      </div>
                    </div>
                    <div className="grid grid-cols-1 items-center gap-3 sm:grid-cols-2">
                      <Field
                        label="工具循环上限（1–100 轮）"
                        type="number"
                        min={1}
                        max={100}
                        value={agentDraft.maxRounds}
                        onChange={(value) => setAgentDraft({ ...agentDraft, maxRounds: value })}
                      />
                      <label className="flex items-center gap-2 pt-4 text-13 text-ink-2">
                        <input
                          type="checkbox"
                          checked={agentDraft.allowBash}
                          onChange={(event) =>
                            setAgentDraft({ ...agentDraft, allowBash: event.target.checked })
                          }
                        />
                        bash 沙箱（关闭后不注册 bash；每次执行仍需审批）
                      </label>
                    </div>
                    <label className="flex flex-col gap-1 text-[11px] text-ink-3">
                      质量门命令（每行 name: command，顺序执行）
                      <textarea
                        rows={3}
                        value={agentDraft.gateText}
                        placeholder="pytest: PYTHONPATH=src .venv/bin/python -m pytest tests -q"
                        onChange={(event) => setAgentDraft({ ...agentDraft, gateText: event.target.value })}
                        className="w-full rounded-md border border-line-strong bg-surface px-2 py-1 font-mono text-13 text-ink focus:border-accent focus:outline-none"
                      />
                      <span className="text-[11px] text-ink-3">在会话 worktree 里执行；任一失败会拒绝合并。</span>
                    </label>
                    <label className="flex flex-col gap-1 text-[11px] text-ink-3">
                      额外技能目录（每行一个，可选）
                      <textarea
                        rows={2}
                        value={agentDraft.skillsText}
                        onChange={(event) => setAgentDraft({ ...agentDraft, skillsText: event.target.value })}
                        className="w-full rounded-md border border-line-strong bg-surface px-2 py-1 font-mono text-13 text-ink focus:border-accent focus:outline-none"
                      />
                    </label>
                    <p className="text-[11px] text-ink-3">
                      helper：{agentQuery.data.zgraph_tool_bin || '随包 zgraph-tool-exec'} · 内核改动仍需重启
                    </p>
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
                />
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
                        <Button
                          variant={skill.enabled ? 'secondary' : 'ghost'}
                          size="sm"
                          aria-pressed={skill.enabled}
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
                      }
                    />
                  ))}
                  {skillsQuery.data && skillsQuery.data.items.length === 0 ? (
                    <p className="px-3 py-2 text-13 text-ink-3">
                      没有发现技能。放到 ~/.ade/skills 或工作区 .ade/skills 下。
                    </p>
                  ) : null}
                </div>
              </section>
            ) : null}

            {tab === 'appearance' ? (
              <section className="flex flex-col gap-3">
                <SectionHeader title="外观" hint="保存在本机浏览器，不写进配置文件" />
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
                  <SectionHeader title="配置原文" hint="看原文 / 手写配置" />
                  <p className="rounded-[var(--radius-card)] border border-line bg-surface-2 px-3 py-2 text-[11.5px] leading-relaxed text-warn">
                    保存会重写文件：手写注释会被冲掉，原文件留在同目录的 <code>.bak</code> 里。
                  </p>
                  <div className="flex flex-wrap items-center gap-2">
                    <Button size="sm" onClick={() => void toggleRaw('config')}>
                      {rawOpen === 'config' ? '收起 portico.yaml' : '看 portico.yaml 原文'}
                    </Button>
                    <Button size="sm" onClick={() => void toggleRaw('models')}>
                      {rawOpen === 'models' ? '收起 models.yaml' : '看 models.yaml 原文'}
                    </Button>
                    {raw?.redacted ? (
                      <span className="text-[11px] text-warn">
                        原文里有 {raw.redacted} 处疑似明文密钥，已盖成 ***
                      </span>
                    ) : null}
                  </div>
                  {rawError ? <p className="text-13 text-bad">读取原文失败：{rawError}</p> : null}
                  {rawOpen && raw ? (
                    <pre className="max-h-[24rem] overflow-auto rounded-[var(--radius-card)] border border-line bg-[#16181d] p-3 text-[11.5px] leading-relaxed text-[#e6e8ec]">
                      {raw.exists ? raw.text : '（这个文件还不存在）'}
                    </pre>
                  ) : null}
                </div>

                <div className="flex flex-col gap-2">
                  <SectionHeader title="密钥" hint={snapshot?.secrets_path}>
                    <span className="text-[11px] text-ink-3">0600 · 只写不回显</span>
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
                        label="密钥值（提交后不再显示）"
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

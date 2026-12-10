/**
 * 设置页（v2 重构）：左导航 + 单行列表 + 点开编辑，参考 DSH 的 Models 设置页。
 *
 * 写配置只有一条路——网关的写入器；这里只负责收集草稿、提交、如实显示结果。
 * 密钥值提交后永不回显（网关的响应里也没有）。
 */

import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '../../api/client'
import type { DeploymentSetting, SettingsRaw, SettingsWriteResponse } from '../../api/types'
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

const TABS: { key: Tab; label: string }[] = [
  { key: 'models', label: '模型与密钥' },
  { key: 'sandbox', label: '沙箱与 agent' },
  { key: 'skills', label: '技能' },
  { key: 'appearance', label: '外观' },
  { key: 'advanced', label: '高级' },
]

const INPUT =
  'w-full rounded-md border border-line-strong bg-surface px-2 py-1 text-13 text-ink placeholder:text-ink-3 focus:border-accent focus:outline-none'

interface FieldProps {
  label: string
  value: string
  onChange: (value: string) => void
  placeholder?: string
  type?: string
  list?: string
  min?: number
  max?: number
}

function Field({ label, value, onChange, placeholder, type = 'text', list, min, max }: FieldProps) {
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
        onChange={(event) => onChange(event.target.value)}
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

/** 区块标题：标题 + 路径/说明 + 右侧动作。 */
function SectionHeader({
  title,
  hint,
  children,
}: {
  title: string
  hint?: string | null
  children?: React.ReactNode
}) {
  return (
    <div className="flex flex-wrap items-center gap-2 border-b border-line pb-2">
      <h2 className="text-15 font-semibold text-ink">{title}</h2>
      {hint ? <span className="truncate text-[11px] text-ink-3" title={hint}>{hint}</span> : null}
      <div className="ml-auto flex items-center gap-2">{children}</div>
    </div>
  )
}

/** 单行列表项：左侧主信息 + 右侧徽章，点击展开编辑。 */
function Row({
  expanded,
  onToggle,
  leading,
  title,
  meta,
  badges,
  action,
}: {
  expanded?: boolean
  onToggle?: () => void
  leading?: React.ReactNode
  title: React.ReactNode
  meta?: React.ReactNode
  badges?: React.ReactNode
  action?: React.ReactNode
}) {
  return (
    <div className="flex items-center gap-2 border-b border-line px-2.5 py-2 last:border-b-0 hover:bg-surface-2">
      {leading}
      <button
        type="button"
        onClick={onToggle}
        className="flex min-w-0 flex-1 items-center gap-2 text-left"
        aria-expanded={expanded}
      >
        <span className="min-w-0 flex-1 truncate text-13 text-ink">{title}</span>
        {meta ? <span className="hidden min-w-0 truncate text-[11px] text-ink-3 sm:block">{meta}</span> : null}
        {badges}
        {onToggle ? (
          <ChevronIcon
            className={`h-3.5 w-3.5 shrink-0 text-ink-3 transition-transform duration-150 ${
              expanded ? 'rotate-180' : ''
            }`}
          />
        ) : null}
      </button>
      {action ? <div className="shrink-0">{action}</div> : null}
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
  const [vendors, setVendors] = useState<VendorDraft[] | null>(null)
  const [models, setModels] = useState<Record<string, DeploymentSetting[]> | null>(null)
  const [defaultAlias, setDefaultAlias] = useState('')
  const [newAlias, setNewAlias] = useState('')
  const [expandedVendor, setExpandedVendor] = useState<number | null>(null)
  const [expandedAlias, setExpandedAlias] = useState<string | null>(null)
  const [secretName, setSecretName] = useState('')
  const [secretValue, setSecretValue] = useState('')
  const [addingSecret, setAddingSecret] = useState(false)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [rawOpen, setRawOpen] = useState<'config' | 'models' | null>(null)
  const [raw, setRaw] = useState<SettingsRaw | null>(null)
  const [rawError, setRawError] = useState<string | null>(null)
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

  // 目录里这个厂商在售的型号：给「补充型号」当候选
  const extraModelCandidates = (provider: string): string[] => {
    const vendor = (catalogQuery.data?.vendors ?? []).find(
      (item) => item.provider === provider.trim(),
    )
    return (vendor?.models ?? []).map((model) => model.id)
  }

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

  // 快照第一次到达时把草稿填上；之后以用户编辑为准，不被轮询覆盖
  useEffect(() => {
    if (!settingsQuery.data || vendors !== null) return
    const drafts = draftsFromSnapshot(settingsQuery.data)
    setVendors(drafts.vendors)
    setModels(drafts.models)
    setDefaultAlias(drafts.defaultAlias)
  }, [settingsQuery.data, vendors])

  // agent 段第一次到达时填草稿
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
    if (busy) return
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      setNotice(await action())
      await refresh()
    } catch (err) {
      setError(err instanceof Error ? err.message : '操作失败')
    } finally {
      setBusy(false)
    }
  }

  const updateVendor = (index: number, patch: Partial<VendorDraft>) =>
    setVendors((list) => (list ?? []).map((item, i) => (i === index ? { ...item, ...patch } : item)))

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
    void run(async () =>
      describe(await api.putModels(payload, { default: defaultAlias || null })),
    )
  }

  const keyStatus = (provider: string) => {
    const saved = snapshot?.vendors.find((item) => item.provider === provider.trim())
    if (!saved?.key) return null
    return saved.key_configured ? 'key 已配置' : 'key 未配置'
  }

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
          <div className="mx-auto flex w-full max-w-3xl flex-col gap-6 px-5 py-5">
            {settingsQuery.isLoading ? <p className="text-13 text-ink-3">正在读取配置…</p> : null}
            {settingsQuery.isError ? (
              <p className="text-13 text-bad">读取配置失败：{settingsQuery.error.message}</p>
            ) : null}

            {tab === 'models' && vendors && models ? (
              <>
                {/* ---------- 厂商 ---------- */}
                <section className="flex flex-col gap-2">
                  <SectionHeader title="厂商" hint={snapshot?.config_path}>
                    <Button
                      variant="primary"
                      size="sm"
                      disabled={busy}
                      onClick={() =>
                        run(async () => describe(await api.putVendors(vendorsPayload(vendors))))
                      }
                    >
                      保存厂商表
                    </Button>
                  </SectionHeader>

                  <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
                    {vendors.map((vendor, index) => {
                      const saved = snapshot?.vendors.find(
                        (item) => item.provider === vendor.provider.trim(),
                      )
                      const status = keyStatus(vendor.provider)
                      const expanded = expandedVendor === index
                      return (
                        <div key={index} className="border-b border-line last:border-b-0">
                          <Row
                            expanded={expanded}
                            onToggle={() => setExpandedVendor(expanded ? null : index)}
                            leading={
                              <span
                                className={`h-2 w-2 shrink-0 rounded-full ${
                                  saved?.key_configured ? 'bg-ok' : 'bg-line-strong'
                                }`}
                                aria-hidden="true"
                              />
                            }
                            title={vendor.name || vendor.provider || '未命名厂商'}
                            meta={
                              <>
                                {vendor.provider || '未填 provider'}
                                {vendor.base_url ? ` · ${vendor.base_url}` : ''}
                                {status ? ` · ${status}` : ''}
                              </>
                            }
                            badges={
                              saved ? null : (
                                <span className="shrink-0 rounded bg-accent-soft px-1 py-px text-[10px] text-accent">
                                  未保存
                                </span>
                              )
                            }
                          />
                          {expanded ? (
                            <div className="flex flex-col gap-3 border-t border-line bg-surface-2 px-3 py-3">
                              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                                <Field
                                  label="provider（LiteLLM 认的名字）"
                                  value={vendor.provider}
                                  onChange={(value) => updateVendor(index, { provider: value })}
                                  placeholder="zhipu"
                                />
                                <Field
                                  label="显示名"
                                  value={vendor.name}
                                  onChange={(value) => updateVendor(index, { name: value })}
                                  placeholder="智谱 GLM"
                                />
                                <Field
                                  label="base_url"
                                  value={vendor.base_url}
                                  onChange={(value) => updateVendor(index, { base_url: value })}
                                  placeholder="https://open.bigmodel.cn/api/paas/v4"
                                />
                                <Field
                                  label="models_url（留空取 base_url/models）"
                                  value={vendor.models_url}
                                  onChange={(value) => updateVendor(index, { models_url: value })}
                                />
                                <Field
                                  label="key（${secret:NAME}，别写明文）"
                                  value={vendor.key}
                                  onChange={(value) => updateVendor(index, { key: value })}
                                  placeholder="${secret:ZHIPUAI_API_KEY}"
                                />
                                <Field
                                  label="补充型号（逗号分隔）"
                                  value={vendor.extra_models}
                                  list={`extra-models-${index}`}
                                  onChange={(value) => updateVendor(index, { extra_models: value })}
                                  placeholder="glm-4, glm-4-air"
                                />
                                <datalist id={`extra-models-${index}`}>
                                  {extraModelCandidates(vendor.provider).map((id) => (
                                    <option key={id} value={id} />
                                  ))}
                                </datalist>
                                <Field
                                  label="备注"
                                  value={vendor.note}
                                  onChange={(value) => updateVendor(index, { note: value })}
                                />
                              </div>
                              <div className="flex items-center gap-2">
                                <Button
                                  variant="danger"
                                  size="sm"
                                  onClick={() => {
                                    setVendors((list) => (list ?? []).filter((_, i) => i !== index))
                                    setExpandedVendor(null)
                                  }}
                                >
                                  删除这个厂商
                                </Button>
                                <span className="text-[11px] text-ink-3">
                                  密钥在「密钥」区维护，这里只填引用名
                                </span>
                              </div>
                            </div>
                          ) : null}
                        </div>
                      )
                    })}
                    <button
                      type="button"
                      onClick={() => {
                        setVendors((list) => [...(list ?? []), emptyVendorDraft()])
                        setExpandedVendor((vendors ?? []).length)
                      }}
                      className="flex w-full items-center justify-center gap-1 px-2.5 py-2 text-13 text-accent hover:bg-surface-2"
                    >
                      ＋ 添加厂商
                    </button>
                  </div>
                </section>

                {/* ---------- 模型别名 ---------- */}
                <section className="flex flex-col gap-2">
                  <SectionHeader title="模型别名" hint={snapshot?.models_path}>
                    <label className="flex items-center gap-1.5 text-[11px] text-ink-3">
                      默认
                      <select
                        className="h-7 rounded-[6px] border border-line-strong bg-surface px-1.5 text-13 text-ink focus:border-accent focus:outline-none"
                        value={defaultAlias}
                        onChange={(event) => setDefaultAlias(event.target.value)}
                      >
                        <option value="">（不设）</option>
                        {aliasNames(models).map((alias) => (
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

                  <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
                    {aliasNames(models).map((alias) => {
                      const deployments = models[alias] ?? []
                      const expanded = expandedAlias === alias
                      return (
                        <div key={alias} className="border-b border-line last:border-b-0">
                          <Row
                            expanded={expanded}
                            onToggle={() => setExpandedAlias(expanded ? null : alias)}
                            title={<span className="font-mono">{alias}</span>}
                            meta={
                              deployments.length
                                ? deployments
                                    .slice(0, 2)
                                    .map((item) => `${item.provider}/${item.model}`)
                                    .join(' · ') +
                                  (deployments.length > 2 ? ` · +${deployments.length - 2}` : '')
                                : '没有部署'
                            }
                            badges={
                              defaultAlias === alias ? (
                                <span className="shrink-0 rounded bg-accent-soft px-1 py-px text-[10px] text-accent">
                                  默认
                                </span>
                              ) : null
                            }
                          />
                          {expanded ? (
                            <div className="flex flex-col gap-2 border-t border-line bg-surface-2 px-3 py-3">
                              {deployments.map((deployment, index) => (
                                <div
                                  key={index}
                                  className="grid grid-cols-1 items-end gap-2 sm:grid-cols-[1fr_1fr_90px_1.4fr_auto]"
                                >
                                  <Field
                                    label="provider"
                                    value={deployment.provider}
                                    onChange={(value) =>
                                      updateDeployment(alias, index, { provider: value })
                                    }
                                  />
                                  <Field
                                    label="model"
                                    value={deployment.model}
                                    onChange={(value) => updateDeployment(alias, index, { model: value })}
                                  />
                                  <Field
                                    label={`priority ${PRIORITY_MIN}–${PRIORITY_MAX}`}
                                    type="number"
                                    min={PRIORITY_MIN}
                                    max={PRIORITY_MAX}
                                    value={String(deployment.priority ?? 100)}
                                    onChange={(value) =>
                                      updateDeployment(alias, index, {
                                        priority: value.trim() === '' ? 100 : Number(value),
                                      })
                                    }
                                  />
                                  <Field
                                    label="base_url（可空）"
                                    value={deployment.base_url ?? ''}
                                    onChange={(value) =>
                                      updateDeployment(alias, index, { base_url: value || null })
                                    }
                                  />
                                  <Button
                                    variant="ghost"
                                    size="sm"
                                    aria-label="删除这个部署"
                                    onClick={() =>
                                      setModels((current) => ({
                                        ...(current ?? {}),
                                        [alias]: (current?.[alias] ?? []).filter((_, i) => i !== index),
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
                                      [alias]: [
                                        ...(current?.[alias] ?? []),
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
                                      delete next[alias]
                                      return next
                                    })
                                    setExpandedAlias(null)
                                    if (defaultAlias === alias) setDefaultAlias('')
                                  }}
                                >
                                  删除别名
                                </Button>
                              </div>
                            </div>
                          ) : null}
                        </div>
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
                          setExpandedAlias(name)
                          setNewAlias('')
                        }}
                      >
                        ＋ 添加别名
                      </Button>
                    </div>
                  </div>
                </section>

                {/* ---------- 密钥 ---------- */}
                <section className="flex flex-col gap-2">
                  <SectionHeader title="密钥" hint={snapshot?.secrets_path}>
                    <span className="text-[11px] text-ink-3">0600 · 只写不回显</span>
                  </SectionHeader>
                  <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
                    {(snapshot?.secrets ?? []).map((secret) => (
                      <Row
                        key={secret.name}
                        title={<span className="font-mono">{secret.name}</span>}
                        meta="已配置"
                        action={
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
                    {addingSecret ? (
                      <div className="grid grid-cols-1 gap-2 border-t border-line bg-surface-2 px-3 py-3 sm:grid-cols-[1fr_1.4fr_auto]">
                        <Field
                          label="密钥名"
                          value={secretName}
                          onChange={setSecretName}
                          placeholder="ZHIPUAI_API_KEY"
                        />
                        <Field
                          label="密钥值（提交后不再显示）"
                          value={secretValue}
                          onChange={setSecretValue}
                          type="password"
                        />
                        <div className="flex items-end gap-2">
                          <Button
                            variant="primary"
                            size="sm"
                            disabled={busy || !secretName.trim() || !secretValue}
                            onClick={() =>
                              run(async () => {
                                const result = await api.putSecret(secretName.trim(), secretValue)
                                setSecretValue('')
                                setSecretName('')
                                setAddingSecret(false)
                                return describe(result)
                              })
                            }
                          >
                            写入
                          </Button>
                          <Button variant="ghost" size="sm" onClick={() => setAddingSecret(false)}>
                            取消
                          </Button>
                        </div>
                      </div>
                    ) : (
                      <button
                        type="button"
                        onClick={() => setAddingSecret(true)}
                        className="flex w-full items-center justify-center gap-1 px-2.5 py-2 text-13 text-accent hover:bg-surface-2"
                      >
                        ＋ 添加密钥
                      </button>
                    )}
                  </div>
                </section>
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
                    <Row
                      key={skill.name}
                      title={
                        <span>
                          <span className="font-medium">{skill.name}</span>
                          <span className="ml-2 text-ink-3">{skill.description}</span>
                        </span>
                      }
                      meta={`${skill.source}${skill.license ? ` · ${skill.license}` : ''}`}
                      action={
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
              <section className="flex flex-col gap-3">
                <SectionHeader title="高级" hint="看原文 / 手写配置" />
                <p className="rounded-[var(--radius-card)] border border-line bg-surface-2 px-3 py-2 text-[11.5px] leading-relaxed text-warn">
                  保存会重写文件：手写注释会被冲掉，原文件留在同目录的 <code>.bak</code> 里。
                  密钥写入 <code>secrets.yaml</code>（0600），提交后不再回显。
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
                  <pre className="max-h-[28rem] overflow-auto rounded-[var(--radius-card)] border border-line bg-[#16181d] p-3 text-[11.5px] leading-relaxed text-[#e6e8ec]">
                    {raw.exists ? raw.text : '（这个文件还不存在）'}
                  </pre>
                ) : null}
              </section>
            ) : null}
          </div>
        </div>
      </div>
    </div>
  )
}

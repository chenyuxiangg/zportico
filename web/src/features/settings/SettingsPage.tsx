/**
 * 设置页：厂商、模型别名、密钥的可视化编辑。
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

const INPUT =
  'w-full rounded-md border border-line-strong px-2 py-1 text-sm text-ink focus:border-portico-500 focus:outline-none'

interface FieldProps {
  label: string
  value: string
  onChange: (value: string) => void
  placeholder?: string
  type?: string
  /** 关联的 datalist id（候选下拉）。 */
  list?: string
  min?: number
  max?: number
}

/** 带标签的输入框。 */
function Field({ label, value, onChange, placeholder, type = 'text', list, min, max }: FieldProps) {
  return (
    <label className="flex flex-col gap-1 text-13 text-ink-2">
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

  const [vendors, setVendors] = useState<VendorDraft[] | null>(null)
  const [models, setModels] = useState<Record<string, DeploymentSetting[]> | null>(null)
  const [defaultAlias, setDefaultAlias] = useState('')
  const [newAlias, setNewAlias] = useState('')
  const [secretName, setSecretName] = useState('')
  const [secretValue, setSecretValue] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [rawOpen, setRawOpen] = useState<'config' | 'models' | null>(null)
  const [agentDraft, setAgentDraft] = useState<null | {
    rootsText: string
    defaultWorkspace: string
    worktreesRoot: string
    maxRounds: string
    allowBash: boolean
    skillsText: string
    gateText: string
  }>(null)
  const [raw, setRaw] = useState<SettingsRaw | null>(null)
  const [rawError, setRawError] = useState<string | null>(null)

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

  // agent 段第一次到达时填草稿；之后以用户编辑为准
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

  // 快照第一次到达时把草稿填上；之后以用户编辑为准，不被轮询覆盖
  useEffect(() => {
    if (!settingsQuery.data || vendors !== null) return
    const drafts = draftsFromSnapshot(settingsQuery.data)
    setVendors(drafts.vendors)
    setModels(drafts.models)
    setDefaultAlias(drafts.defaultAlias)
  }, [settingsQuery.data, vendors])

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

  const snapshot = settingsQuery.data

  return (
    <div className="mx-auto flex w-full max-w-4xl flex-1 flex-col gap-6 overflow-y-auto px-5 py-6">
      <div className="flex items-center gap-3">
        <h1 className="text-lg font-semibold text-ink">设置</h1>
        <Button variant="ghost" onClick={onClose}>
          返回对话
        </Button>
      </div>

      <p className="rounded-lg border border-line bg-surface-2 px-3 py-2 text-13 text-warn">
        保存会直接改写配置文件：手写注释会被冲掉，原文件留在同目录的 <code>.bak</code> 里。
        密钥写进 <code>secrets.yaml</code>（0600），提交后不再回显。
      </p>

      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-13 text-ink-2">改之前先看原文：</span>
          <Button onClick={() => void toggleRaw('config')}>
            {rawOpen === 'config' ? '收起 portico.yaml' : '看 portico.yaml 原文'}
          </Button>
          <Button onClick={() => void toggleRaw('models')}>
            {rawOpen === 'models' ? '收起 models.yaml' : '看 models.yaml 原文'}
          </Button>
          {raw?.redacted ? (
            <span className="text-13 text-warn">
              原文里有 {raw.redacted} 处疑似明文密钥，已盖成 ***
            </span>
          ) : null}
        </div>
        {rawError ? <p className="text-sm text-bad">读取原文失败：{rawError}</p> : null}
        {rawOpen && raw ? (
          <pre className="max-h-80 overflow-auto rounded-lg border border-line bg-slate-900 p-3 text-13 leading-relaxed text-slate-100">
            {raw.exists ? raw.text : '（这个文件还不存在）'}
          </pre>
        ) : null}
      </div>

      {error ? (
        <div role="alert" className="rounded-lg border border-line bg-surface-2 px-3 py-2 text-sm text-bad">
          {error}
        </div>
      ) : null}
      {notice ? (
        <div role="status" className="rounded-lg border border-emerald-200 bg-surface-2 px-3 py-2 text-sm text-emerald-800">
          {notice}
        </div>
      ) : null}

      {settingsQuery.isLoading ? <p className="text-sm text-ink-3">正在读取配置…</p> : null}
      {settingsQuery.isError ? (
        <p className="text-sm text-bad">读取配置失败：{settingsQuery.error.message}</p>
      ) : null}

      {vendors && models ? (
        <>
          {/* ---------- 厂商 ---------- */}
          <section className="flex flex-col gap-3">
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold text-ink">厂商</h2>
              <span className="text-13 text-ink-3">{snapshot?.config_path}</span>
            </div>

            {vendors.map((vendor, index) => (
              <div key={index} className="rounded-lg border border-line bg-surface p-3">
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  <Field
                    label="provider（LiteLLM 认的名字）"
                    value={vendor.provider}
                    onChange={(value) =>
                      setVendors((list) =>
                        (list ?? []).map((item, i) => (i === index ? { ...item, provider: value } : item)),
                      )
                    }
                    placeholder="zhipu"
                  />
                  <Field
                    label="显示名"
                    value={vendor.name}
                    onChange={(value) =>
                      setVendors((list) =>
                        (list ?? []).map((item, i) => (i === index ? { ...item, name: value } : item)),
                      )
                    }
                    placeholder="智谱 GLM"
                  />
                  <Field
                    label="base_url"
                    value={vendor.base_url}
                    onChange={(value) =>
                      setVendors((list) =>
                        (list ?? []).map((item, i) => (i === index ? { ...item, base_url: value } : item)),
                      )
                    }
                    placeholder="https://open.bigmodel.cn/api/paas/v4"
                  />
                  <Field
                    label="models_url（留空取 base_url/models）"
                    value={vendor.models_url}
                    onChange={(value) =>
                      setVendors((list) =>
                        (list ?? []).map((item, i) => (i === index ? { ...item, models_url: value } : item)),
                      )
                    }
                  />
                  <Field
                    label="key（${secret:NAME}，别写明文）"
                    value={vendor.key}
                    onChange={(value) =>
                      setVendors((list) =>
                        (list ?? []).map((item, i) => (i === index ? { ...item, key: value } : item)),
                      )
                    }
                    placeholder="${secret:ZHIPUAI_API_KEY}"
                  />
                  <Field
                    label="补充型号（逗号分隔）"
                    value={vendor.extra_models}
                    list={`extra-models-${index}`}
                    onChange={(value) =>
                      setVendors((list) =>
                        (list ?? []).map((item, i) => (i === index ? { ...item, extra_models: value } : item)),
                      )
                    }
                    placeholder="glm-4, glm-4-air"
                  />
                  <datalist id={`extra-models-${index}`}>
                    {extraModelCandidates(vendor.provider).map((id) => (
                      <option key={id} value={id} />
                    ))}
                  </datalist>
                  <div className="sm:col-span-2">
                    <Field
                      label="备注"
                      value={vendor.note}
                      onChange={(value) =>
                        setVendors((list) =>
                          (list ?? []).map((item, i) => (i === index ? { ...item, note: value } : item)),
                        )
                      }
                    />
                  </div>
                </div>
                <div className="mt-2 flex items-center gap-2">
                  <Button
                    variant="danger"
                    onClick={() => setVendors((list) => (list ?? []).filter((_, i) => i !== index))}
                  >
                    删除这个厂商
                  </Button>
                  {(() => {
                    // 按 provider 认人：草稿可以删行、改名，用下标会指着别的厂商。
                    const saved = snapshot?.vendors.find(
                      (item) => item.provider === vendor.provider.trim(),
                    )
                    if (!saved?.key) return null
                    return (
                      <span className="text-13 text-ink-3">
                        密钥{saved.key_configured ? '已配置' : '未配置'}
                      </span>
                    )
                  })()}
                </div>
              </div>
            ))}

            <div className="flex gap-2">
              <Button onClick={() => setVendors((list) => [...(list ?? []), emptyVendorDraft()])}>
                添加厂商
              </Button>
              <Button
                variant="primary"
                disabled={busy}
                onClick={() =>
                  run(async () => describe(await api.putVendors(vendorsPayload(vendors))))
                }
              >
                保存厂商表
              </Button>
            </div>
          </section>

          {/* ---------- 模型别名 ---------- */}
          <section className="flex flex-col gap-3">
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold text-ink">模型别名</h2>
              <span className="text-13 text-ink-3">{snapshot?.models_path}</span>
            </div>

            {aliasNames(models).map((alias) => (
              <div key={alias} className="rounded-lg border border-line bg-surface p-3">
                <div className="mb-2 flex items-center gap-2">
                  <span className="font-mono text-sm text-ink">{alias}</span>
                  <Button
                    variant="danger"
                    onClick={() =>
                      setModels((current) => {
                        const next = { ...(current ?? {}) }
                        delete next[alias]
                        return next
                      })
                    }
                  >
                    删除别名
                  </Button>
                </div>

                {(models[alias] ?? []).map((deployment, index) => (
                  <div key={index} className="mb-2 grid grid-cols-1 gap-2 sm:grid-cols-4">
                    <Field
                      label="provider"
                      value={deployment.provider}
                      onChange={(value) =>
                        setModels((current) => ({
                          ...(current ?? {}),
                          [alias]: (current?.[alias] ?? []).map((item, i) =>
                            i === index ? { ...item, provider: value } : item,
                          ),
                        }))
                      }
                    />
                    <Field
                      label="model"
                      value={deployment.model}
                      onChange={(value) =>
                        setModels((current) => ({
                          ...(current ?? {}),
                          [alias]: (current?.[alias] ?? []).map((item, i) =>
                            i === index ? { ...item, model: value } : item,
                          ),
                        }))
                      }
                    />
                    <Field
                      label={`priority（${PRIORITY_MIN}–${PRIORITY_MAX}，越小越优先）`}
                      type="number"
                      min={PRIORITY_MIN}
                      max={PRIORITY_MAX}
                      value={String(deployment.priority ?? 100)}
                      onChange={(value) =>
                        setModels((current) => ({
                          ...(current ?? {}),
                          [alias]: (current?.[alias] ?? []).map((item, i) =>
                            i === index
                              ? // 清空等于没填：回到默认 100，别变成 0 顶到最前面
                                { ...item, priority: value.trim() === '' ? 100 : Number(value) }
                              : item,
                          ),
                        }))
                      }
                    />
                    <Field
                      label="base_url（可空）"
                      value={deployment.base_url ?? ''}
                      onChange={(value) =>
                        setModels((current) => ({
                          ...(current ?? {}),
                          [alias]: (current?.[alias] ?? []).map((item, i) =>
                            i === index ? { ...item, base_url: value || null } : item,
                          ),
                        }))
                      }
                    />
                  </div>
                ))}

                <Button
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
                  添加部署
                </Button>
              </div>
            ))}

            <div className="flex flex-wrap items-end gap-2">
              <div className="w-48">
                <Field label="新别名" value={newAlias} onChange={setNewAlias} placeholder="smart" />
              </div>
              <Button
                onClick={() => {
                  const name = newAlias.trim()
                  if (!name) return
                  setModels((current) => ({ ...(current ?? {}), [name]: [] }))
                  setNewAlias('')
                }}
              >
                添加别名
              </Button>
              <div className="w-48">
                <label className="flex flex-col gap-1 text-13 text-ink-2">
                  默认别名
                  <select
                    className={INPUT}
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
              </div>
              <Button
                variant="primary"
                disabled={busy}
                onClick={() => {
                  const problem = findPriorityProblem(models)
                  if (problem) {
                    setError(problem)
                    setNotice(null)
                    return
                  }
                  void run(async () =>
                    describe(
                      await api.putModels(modelsPayload(models), { default: defaultAlias || null }),
                    ),
                  )
                }}
              >
                保存别名与路由
              </Button>
            </div>
          </section>

          {/* ---------- 密钥 ---------- */}
          <section className="flex flex-col gap-3">
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold text-ink">密钥</h2>
              <span className="text-13 text-ink-3">{snapshot?.secrets_path}</span>
            </div>

            <ul className="flex flex-col gap-1">
              {(snapshot?.secrets ?? []).map((secret) => (
                <li
                  key={secret.name}
                  className="flex items-center gap-2 rounded-md border border-line bg-surface px-3 py-1.5 text-sm"
                >
                  <span className="font-mono text-ink">{secret.name}</span>
                  <span className="text-13 text-ink-3">已配置</span>
                  <Button
                    variant="danger"
                    className="ml-auto"
                    disabled={busy}
                    onClick={() =>
                      run(async () => describe(await api.deleteSecret(secret.name)))
                    }
                  >
                    删除
                  </Button>
                </li>
              ))}
              {(snapshot?.secrets ?? []).length === 0 ? (
                <li className="text-sm text-ink-3">还没有配置任何密钥。</li>
              ) : null}
            </ul>

            <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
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
              <div className="flex items-end">
                <Button
                  variant="primary"
                  disabled={busy || !secretName.trim() || !secretValue}
                  onClick={() =>
                    run(async () => {
                      const result = await api.putSecret(secretName.trim(), secretValue)
                      setSecretValue('')
                      return describe(result)
                    })
                  }
                >
                  写入密钥
                </Button>
              </div>
            </div>
          </section>

          {/* ---------- 技能 ---------- */}
          <section className="flex flex-col gap-3">
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold text-ink">技能</h2>
              <span className="text-13 text-ink-3">
                {skillsQuery.data && !skillsQuery.data.available
                  ? 'skills 插件未启用'
                  : 'SKILL.md · 目录注入 + 按需加载'}
              </span>
            </div>
            {skillsQuery.isError ? (
              <p className="text-13 text-bad">读取技能失败：{skillsQuery.error.message}</p>
            ) : null}
            {skillsQuery.data?.items.length ? (
              <div className="overflow-hidden rounded-lg border border-line bg-surface">
                {skillsQuery.data.items.map((skill) => (
                  <div
                    key={skill.name}
                    className="flex items-start gap-3 border-b border-line px-3 py-2 last:border-b-0"
                  >
                    <div className="min-w-0 flex-1">
                      <p className="text-13 font-medium text-ink">
                        {skill.name}
                        <span className="ml-2 font-normal text-ink-3">{skill.description}</span>
                      </p>
                      <p className="truncate text-[11px] text-ink-3" title={skill.path}>
                        {skill.source}
                        {skill.license ? ` · ${skill.license}` : ''} · {skill.path}
                      </p>
                    </div>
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
                  </div>
                ))}
              </div>
            ) : null}
            {skillsQuery.data && skillsQuery.data.items.length === 0 ? (
              <p className="text-13 text-ink-3">没有发现技能。放到 ~/.ade/skills 或工作区 .ade/skills 下。</p>
            ) : null}
          </section>

          {/* ---------- 外观 ---------- */}
          <section className="flex flex-col gap-3">
            <h2 className="text-sm font-semibold text-ink">外观</h2>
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
            <p className="text-13 text-ink-3">选择保存在本机浏览器，不写进配置文件。</p>
          </section>

          {/* ---------- 沙箱与 agent ---------- */}
          <section className="flex flex-col gap-3">
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold text-ink">沙箱与 agent</h2>
              <span className="text-13 text-ink-3">
                写入 portico.yaml（.bak 保留）；保存后相关插件自动重读
              </span>
            </div>
            {agentQuery.isError ? (
              <p className="text-13 text-bad">读取 agent 配置失败：{agentQuery.error.message}</p>
            ) : agentDraft && agentQuery.data ? (
              <div className="flex flex-col gap-3 rounded-lg border border-line bg-surface p-3">
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <label className="flex flex-col gap-1">
                    <span className="text-13 text-ink-2">允许的目录（每行一个，必须存在）</span>
                    <textarea
                      rows={3}
                      value={agentDraft.rootsText}
                      onChange={(event) =>
                        setAgentDraft({ ...agentDraft, rootsText: event.target.value })
                      }
                      className="w-full rounded-md border border-line-strong px-2 py-1 font-mono text-13 text-ink focus:border-accent focus:outline-none"
                    />
                  </label>
                  <label className="flex flex-col gap-1">
                    <span className="text-13 text-ink-2">默认工作区（须在允许目录内）</span>
                    <input
                      value={agentDraft.defaultWorkspace}
                      onChange={(event) =>
                        setAgentDraft({ ...agentDraft, defaultWorkspace: event.target.value })
                      }
                      className="rounded-md border border-line-strong px-2 py-1 font-mono text-13 text-ink focus:border-accent focus:outline-none"
                    />
                    <span className="text-13 text-ink-3">worktree 根（仓库内相对路径）</span>
                    <input
                      value={agentDraft.worktreesRoot}
                      onChange={(event) =>
                        setAgentDraft({ ...agentDraft, worktreesRoot: event.target.value })
                      }
                      className="rounded-md border border-line-strong px-2 py-1 font-mono text-13 text-ink focus:border-accent focus:outline-none"
                    />
                  </label>
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <label className="flex flex-col gap-1">
                    <span className="text-13 text-ink-2">工具循环上限（1–100 轮）</span>
                    <input
                      type="number"
                      min={1}
                      max={100}
                      value={agentDraft.maxRounds}
                      onChange={(event) =>
                        setAgentDraft({ ...agentDraft, maxRounds: event.target.value })
                      }
                      className="w-24 rounded-md border border-line-strong px-2 py-1 text-13 text-ink focus:border-accent focus:outline-none"
                    />
                  </label>
                  <label className="flex items-center gap-2 text-13 text-ink-2">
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

                <label className="flex flex-col gap-1">
                  <span className="text-13 text-ink-2">质量门命令（每行 name: command，顺序执行）</span>
                  <textarea
                    rows={3}
                    value={agentDraft.gateText}
                    placeholder={'pytest: PYTHONPATH=src .venv/bin/python -m pytest tests -q'}
                    onChange={(event) =>
                      setAgentDraft({ ...agentDraft, gateText: event.target.value })
                    }
                    className="w-full rounded-md border border-line-strong px-2 py-1 font-mono text-13 text-ink focus:border-accent focus:outline-none"
                  />
                  <span className="text-13 text-ink-3">
                    在会话 worktree 里执行；任一失败会拒绝合并。
                  </span>
                </label>

                <label className="flex flex-col gap-1">
                  <span className="text-13 text-ink-2">额外技能目录（每行一个，可选）</span>
                  <textarea
                    rows={2}
                    value={agentDraft.skillsText}
                    onChange={(event) =>
                      setAgentDraft({ ...agentDraft, skillsText: event.target.value })
                    }
                    className="w-full rounded-md border border-line-strong px-2 py-1 font-mono text-13 text-ink focus:border-accent focus:outline-none"
                  />
                </label>

                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    variant="primary"
                    disabled={busy}
                    onClick={() => {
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
                  <span className="text-13 text-ink-3">
                    helper：{agentQuery.data.zgraph_tool_bin || '随包 zgraph-tool-exec'} · 内核改动仍需重启
                  </span>
                </div>
              </div>
            ) : (
              <p className="text-13 text-ink-3">读取中…</p>
            )}
          </section>
        </>
      ) : null}
    </div>
  )
}

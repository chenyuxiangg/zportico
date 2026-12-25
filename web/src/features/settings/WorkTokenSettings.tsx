import { useEffect, useMemo, useState } from 'react'

import { api } from '../../api/client'
import type { WorkTokenDetail, WorkTokenOptions, WorkTokenSummary } from '../../api/types'
import { Button } from '../../components/Button'
import { Modal } from '../../components/Modal'
import { MOBILE_QUERY, useMediaQuery } from '../../lib/useMediaQuery'
import { WorkTokenCredentialDialog } from './WorkTokenCredentialDialog'
import { WorkTokenFormBody } from './WorkTokenForm'
import {
  defaultToolsAllow,
  emptyForm,
  formToGrants,
  fromLocalInput,
  grantsToForm,
  hasBlockingIssue,
  isUntouchedDefault,
  summarizeForm,
  syncDefaultTools,
  toLocalInput,
  validateForm,
  type WorkTokenForm,
} from './workTokenDraft'

/** 模板 = 一份部分表单；用户点一下就落进表单，之后随便改。 */
const TEMPLATES: { name: string; hint: string; patch: Partial<WorkTokenForm> }[] = [
  {
    name: '只读代码审查',
    hint: '读工作区、只读三件套、不出网',
    patch: {
      toolsAllow: ['read', 'glob', 'grep'],
      // 模板是一份完整意图：连 deny 一起重置，不然上一次模板留下的黑名单会跟过来。
      toolsDeny: [],
      fs: [{ root: '$workspace', mode: 'ro' }],
      repos: [],
      networkMode: 'none',
    },
  },
  {
    name: '本地开发',
    hint: '读写工作区、可跑 bash、不推送',
    patch: {
      toolsAllow: [
        'read',
        'write',
        'edit',
        'glob',
        'grep',
        'bash',
        'job_start',
        'job_list',
        'job_output',
        'job_kill',
        'git_commit',
        'git_sync',
      ],
      toolsDeny: ['git_push'],
      fs: [{ root: '$workspace', mode: 'rw' }],
      repos: [],
      networkMode: 'any',
    },
  },
  {
    name: 'GitHub 推送',
    hint: '改代码 + 可推送；记得在仓库行选凭证和分支',
    patch: {
      toolsAllow: [
        'read',
        'write',
        'edit',
        'glob',
        'grep',
        'git_commit',
        'git_sync',
        'git_push',
      ],
      toolsDeny: ['bash'],
      fs: [{ root: '$workspace', mode: 'rw' }],
      repos: [],
      networkMode: 'none',
    },
  },
]

type Draft = {
  id: string | null
  form: WorkTokenForm
  version: number | null
  /**
   * 新建草稿打开时的默认工具集合；只用于判断用户是否动过勾选。
   * 编辑已有令牌时没有默认值，留空数组。
   */
  openingTools: string[]
}

const blankDraft = (options: WorkTokenOptions | null): Draft => {
  const toolsAllow = defaultToolsAllow(options)
  return {
    id: null,
    form: { ...emptyForm(), toolsAllow },
    version: null,
    openingTools: toolsAllow,
  }
}

function draftFrom(token: WorkTokenDetail): Draft {
  return {
    id: token.id,
    form: {
      ...grantsToForm(token.grants),
      name: token.name,
      description: token.description,
      enabled: token.enabled,
      expiresAt: toLocalInput(token.expires_at),
    },
    version: token.version,
    openingTools: [],
  }
}

function badges(token: WorkTokenSummary): string[] {
  const out = [`工具 ${token.summary.tools}`, `目录 ${token.summary.fs}`]
  if (token.summary.repos > 0) out.push(`仓库 ${token.summary.repos}`)
  if (token.summary.network !== 'none') out.push(`网络 ${token.summary.network}`)
  if (token.summary.secrets > 0) out.push(`凭证 ${token.summary.secrets}`)
  if (token.summary.skills > 0) out.push(`技能 ${token.summary.skills}`)
  return out
}

/**
 * 设置页「工作令牌」：列表 + 表单式编辑器。
 *
 * 编辑器不再让人手写 grants JSON：六段式表单是唯一编辑面，右侧实时跑部署上限
 * 检查并给出预览，JSON 只作为「高级」里的只读镜像。保存前服务端仍会再校验一次
 * （这里只把能提前告知的越界变成编辑期提示）。
 */
export function WorkTokenSettings({ onDirtyChange }: { onDirtyChange?: (dirty: boolean) => void }) {
  const [items, setItems] = useState<WorkTokenSummary[]>([])
  const [options, setOptions] = useState<WorkTokenOptions | null>(null)
  const [draft, setDraft] = useState<Draft | null>(null)
  const [credentialOpen, setCredentialOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  // 手机放不下五列（表格会把「操作」挤出屏幕），窄屏换卡片；两套布局只渲染一份，
  // 不是 CSS 隐藏两份——否则同一个令牌名在 DOM 里出现两次，读屏与 E2E 定位都会撞车。
  const isMobile = useMediaQuery(MOBILE_QUERY)

  useEffect(() => {
    // 令牌编辑器是独立草稿；打开就算未保存（关闭编辑器会丢）。
    onDirtyChange?.(draft !== null || credentialOpen)
  }, [draft, credentialOpen, onDirtyChange])

  const reload = async () => {
    const [list, opts] = await Promise.all([api.listWorkTokens(), api.workTokenOptions()])
    setItems(list.items)
    setOptions(opts)
  }

  useEffect(() => {
    let cancelled = false
    Promise.all([api.listWorkTokens(), api.workTokenOptions()])
      .then(([list, opts]) => {
        if (cancelled) return
        setItems(list.items)
        setOptions(opts)
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '读取工作令牌失败')
      })
    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    if (!options) return
    // options 可能比草稿晚到：新建草稿此时还是兜底工具集，需要切到服务端
    // 工具表。只有用户没动过勾选时才切；手动改过（含点模板）一律保留。
    // 编辑已有令牌（id 非空）绝不补默认，旧 grants 原样保留。
    setDraft((prev) => {
      if (!prev || prev.id !== null) return prev
      const nextDefault = defaultToolsAllow(options)
      const nextTools = syncDefaultTools(prev.form.toolsAllow, prev.openingTools, nextDefault)
      const toolsChanged = !isUntouchedDefault(prev.form.toolsAllow, nextTools)
      const defaultChanged = !isUntouchedDefault(prev.openingTools, nextDefault)
      if (!toolsChanged && !defaultChanged) return prev
      return {
        ...prev,
        form: toolsChanged ? { ...prev.form, toolsAllow: nextTools } : prev.form,
        openingTools: nextDefault,
      }
    })
  }, [options])

  const openNew = () => {
    setError(null)
    setNotice(null)
    setDraft(blankDraft(options))
  }

  const openEdit = async (id: string) => {
    setError(null)
    setNotice(null)
    try {
      setDraft(draftFrom(await api.getWorkToken(id)))
    } catch (err) {
      setError(err instanceof Error ? err.message : '读取令牌失败')
    }
  }

  const patchForm = (patch: Partial<WorkTokenForm>) => {
    setDraft((prev) => (prev ? { ...prev, form: { ...prev.form, ...patch } } : prev))
  }

  const issues = useMemo(
    () => (draft ? validateForm(draft.form, options) : []),
    [draft, options],
  )
  const blocked = hasBlockingIssue(issues)
  const preview = useMemo(() => (draft ? summarizeForm(draft.form) : null), [draft])

  const save = async () => {
    if (!draft || busy) return
    if (blocked) {
      setError('先修掉下面的错误再保存')
      return
    }
    setBusy(true)
    setError(null)
    setNotice(null)
    const grants = formToGrants(draft.form)
    try {
      if (draft.id) {
        await api.updateWorkToken(draft.id, {
          name: draft.form.name.trim(),
          description: draft.form.description,
          grants,
          enabled: draft.form.enabled,
          expires_at: fromLocalInput(draft.form.expiresAt),
          expected_version: draft.version ?? undefined,
        })
      } else {
        await api.createWorkToken({
          name: draft.form.name.trim(),
          description: draft.form.description,
          grants,
          enabled: draft.form.enabled,
          expires_at: fromLocalInput(draft.form.expiresAt),
        })
      }
      setDraft(null)
      setNotice(
        draft.form.enabled
          ? '已保存并启用'
          : '已保存（默认禁用）：核对预览无误后，在列表里点「启用」才会对会话生效',
      )
      await reload()
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setBusy(false)
    }
  }

  const toggle = async (token: WorkTokenSummary) => {
    setBusy(true)
    setError(null)
    try {
      if (token.enabled) await api.disableWorkToken(token.id)
      else await api.enableWorkToken(token.id)
      await reload()
    } catch (err) {
      setError(err instanceof Error ? err.message : '操作失败')
    } finally {
      setBusy(false)
    }
  }

  const remove = async (token: WorkTokenSummary) => {
    if (!window.confirm(`物理删除令牌「${token.name}」？绑定会一并解除。`)) return
    setBusy(true)
    setError(null)
    try {
      await api.deleteWorkToken(token.id)
      await reload()
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除失败')
    } finally {
      setBusy(false)
    }
  }

  const duplicate = async (token: WorkTokenSummary) => {
    setBusy(true)
    setError(null)
    try {
      await api.duplicateWorkToken(token.id)
      await reload()
    } catch (err) {
      setError(err instanceof Error ? err.message : '复制失败')
    } finally {
      setBusy(false)
    }
  }

  const verifyCredential = async (name: string) => {
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const result = await api.verifyWorkCredential(name)
      const scope = result.ok
        ? result.can_push
          ? '可读可推送'
          : result.can_read
            ? '可读，不可推送'
            : result.can_read === null && result.can_push === null
              ? '凭证有效（没指定仓库，未判断读写权限）'
              : '凭证有效，但仓库不可读'
        : '未通过'
      setNotice(`凭证 ${name}：${scope}。${result.detail}`)
      await reload()
    } catch (err) {
      setError(err instanceof Error ? err.message : '探测凭证失败')
    } finally {
      setBusy(false)
    }
  }

  const removeCredential = async (name: string) => {
    if (!window.confirm(`删除凭证「${name}」？secrets.yaml 里的值会一起删掉。`)) return
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      await api.deleteWorkCredential(name, true)
      setNotice(`已删除凭证 ${name}`)
      await reload()
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除凭证失败')
    } finally {
      setBusy(false)
    }
  }

  const limits = useMemo(() => {
    if (!options) return null
    return (
      <div className="rounded-[var(--radius-card)] border border-line bg-surface-2 px-3 py-2 text-13 leading-5 text-ink-3">
        可授权目录：{options.grantable_roots.join('、') || '（未配置）'}
        <br />
        可引用凭证：界面登记 {options.credentials.filter((item) => item.registered).length} 把
        {options.grantable_secrets.length > 0
          ? `；部署白名单上限：${options.grantable_secrets.join('、')}`
          : '；部署未设白名单（登记即可用）'}
        <br />
        仓库 host：{options.allowed_repo_hosts.join('、') || '（未配置）'} · 模式：{options.mode}
      </div>
    )
  }, [options])

  return (
    <section className="flex flex-col gap-3" aria-label="工作令牌">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-15 font-semibold text-ink">工作令牌</h2>
          <p className="mt-0.5 text-13 text-ink-3">
            令牌是服务端授权包；绑定到会话或项目后，其工具/目录/仓库/网络/凭证权限对该会话的 agent 生效。
          </p>
        </div>
        <Button type="button" onClick={openNew}>
          新建令牌
        </Button>
      </div>

      {error ? <p className="text-13 text-bad">{error}</p> : null}
      {notice ? <p className="text-13 text-ok">✓ {notice}</p> : null}
      {limits}

      <div className="overflow-hidden rounded-[var(--radius-card)] border border-line">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-surface-2 px-3 py-2">
          <div>
            <span className="text-13 font-medium text-ink">凭证</span>
            <span className="ml-2 text-13 text-ink-3">
              界面登记的凭证可直接被令牌引用；值只存 secrets.yaml，不回显
            </span>
          </div>
          <Button size="sm" type="button" onClick={() => setCredentialOpen(true)}>
            添加凭证
          </Button>
        </div>
        <ul className="divide-y divide-line">
          {options?.credentials.length === 0 ? (
            <li className="px-3 py-3 text-13 text-ink-3">
              还没有凭证。需要推送代码或访问私有仓库时，先「添加凭证」。
            </li>
          ) : null}
          {options?.credentials.map((item) => (
            <li key={item.name} className="flex flex-wrap items-center gap-x-2 gap-y-1 px-3 py-2 text-13">
              <span className="font-mono text-ink [overflow-wrap:anywhere]">{item.name}</span>
              <span className="text-ink-3">
                {item.platform}/{item.kind}
              </span>
              {item.registered ? (
                <span className="text-ok">已登记</span>
              ) : (
                <span className="text-ink-3">部署白名单</span>
              )}
              {item.configured ? null : <span className="text-warn">还没填值</span>}
              {item.last_verify_ok === true ? (
                <span className="text-ok">
                  上次验证通过
                  {item.last_verified_at ? `（${item.last_verified_at.slice(0, 16).replace('T', ' ')}）` : ''}
                </span>
              ) : item.last_verify_ok === false ? (
                <span className="text-bad">上次验证未通过：{item.last_verify_detail}</span>
              ) : (
                <span className="text-ink-3">未验证</span>
              )}
              <div className="ml-auto flex items-center gap-1">
                <button
                  type="button"
                  disabled={busy || !item.configured}
                  className="rounded px-1.5 py-1 text-13 text-accent hover:bg-surface-2 disabled:opacity-40"
                  onClick={() => void verifyCredential(item.name)}
                >
                  测试
                </button>
                {item.registered ? (
                  <button
                    type="button"
                    disabled={busy}
                    className="rounded px-1.5 py-1 text-13 text-bad hover:bg-surface-2 disabled:opacity-40"
                    onClick={() => void removeCredential(item.name)}
                  >
                    删除
                  </button>
                ) : null}
              </div>
            </li>
          ))}
        </ul>
      </div>

      {/* 令牌列表：桌面用表格（权限与操作不换行，窄列不再把「网络 any」这种
          词拆成两行）；手机放不下五列，表格会把「操作」挤出屏幕，改为卡片。 */}
      <div className="overflow-hidden rounded-[var(--radius-card)] border border-line">
        {isMobile ? (
          <ul className="divide-y divide-line">
            {items.length === 0 ? (
              <li className="px-3 py-4 text-13 text-ink-3">
                还没有工作令牌。先建一张「只读代码审查」或「本地开发」。
              </li>
            ) : null}
            {items.map((token) => (
              <li key={token.id} className="flex flex-col gap-1.5 px-3 py-2.5">
                <div className="flex items-start gap-2">
                  <div className="min-w-0 flex-1">
                    <div className="text-13 font-medium text-ink [overflow-wrap:anywhere]">{token.name}</div>
                    <div className="text-12 text-ink-3 [overflow-wrap:anywhere]">
                      {token.description || token.id}
                    </div>
                  </div>
                  <span className="shrink-0 text-12">
                    <TokenStatus token={token} />
                  </span>
                </div>
                <div className="flex flex-wrap gap-x-2 gap-y-0.5 text-12 text-ink-2">
                  {badges(token).map((badge) => (
                    <span key={badge} className="whitespace-nowrap">
                      {badge}
                    </span>
                  ))}
                  <span className="whitespace-nowrap text-ink-3">
                    {token.bound.projects} 项目 / {token.bound.sessions} 会话
                  </span>
                </div>
                <TokenActions
                  token={token}
                  onEdit={() => void openEdit(token.id)}
                  onDuplicate={() => void duplicate(token)}
                  onToggle={() => void toggle(token)}
                  onRemove={() => void remove(token)}
                />
              </li>
            ))}
          </ul>
        ) : (
          <table className="w-full text-13">
            <thead className="bg-surface-2 text-left text-13 text-ink-3">
              <tr>
                <th className="px-3 py-2">名称</th>
                <th className="px-3 py-2">权限</th>
                <th className="whitespace-nowrap px-3 py-2">绑定</th>
                <th className="whitespace-nowrap px-3 py-2">状态</th>
                <th className="whitespace-nowrap px-3 py-2 text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              {items.length === 0 ? (
                <tr>
                  <td className="px-3 py-4 text-ink-3" colSpan={5}>
                    还没有工作令牌。先建一张「只读代码审查」或「本地开发」。
                  </td>
                </tr>
              ) : null}
              {items.map((token) => (
                <tr key={token.id} className="border-t border-line align-top">
                  <td className="px-3 py-2">
                    <div className="font-medium text-ink [overflow-wrap:anywhere]">{token.name}</div>
                    <div
                      className="text-13 text-ink-3 [overflow-wrap:anywhere]"
                      title={token.description || token.id}
                    >
                      {token.description || token.id}
                    </div>
                  </td>
                  <td className="px-3 py-2 text-13 text-ink-2">
                    <div className="flex flex-wrap gap-x-2 gap-y-0.5">
                      {badges(token).map((badge) => (
                        <span key={badge} className="whitespace-nowrap">
                          {badge}
                        </span>
                      ))}
                    </div>
                  </td>
                  <td className="whitespace-nowrap px-3 py-2 text-13 text-ink-2">
                    {token.bound.projects} 项目 / {token.bound.sessions} 会话
                  </td>
                  <td className="whitespace-nowrap px-3 py-2 text-13">
                    <TokenStatus token={token} />
                  </td>
                  <td className="px-3 py-2">
                    <TokenActions
                      token={token}
                      onEdit={() => void openEdit(token.id)}
                      onDuplicate={() => void duplicate(token)}
                      onToggle={() => void toggle(token)}
                      onRemove={() => void remove(token)}
                    />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      {draft ? (
        <Modal
          ariaLabel="编辑工作令牌"
          onClose={() => setDraft(null)}
          busy={busy}
          closeOnBackdrop={false}
          overlayClassName="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4"
          className="flex max-h-[92vh] w-full max-w-5xl flex-col overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface shadow-[var(--shadow-pop)]"
        >
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-3">
            <h3 className="text-15 font-semibold text-ink">
              {draft.id ? '编辑工作令牌' : '新建工作令牌'}
            </h3>
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-13 text-ink-3">模板</span>
              {TEMPLATES.map((template) => (
                <button
                  key={template.name}
                  type="button"
                  title={template.hint}
                  className="rounded-full border border-line px-2.5 py-1 text-13 text-ink-2 hover:bg-surface-2"
                  onClick={() => patchForm(template.patch)}
                >
                  {template.name}
                </button>
              ))}
            </div>
          </div>

          {/* 手机：整块一起滚（两列会挤成两个小滚动区）；桌面：各列独立滚。 */}
          <div className="grid min-h-0 flex-1 gap-0 overflow-y-auto md:grid-cols-[1.6fr_1fr] md:overflow-hidden">
            <div className="min-w-0 border-line p-4 md:min-h-0 md:overflow-y-auto md:border-r">
              <WorkTokenFormBody
                form={draft.form}
                options={options}
                onChange={patchForm}
                onRequestCredential={() => setCredentialOpen(true)}
              />
            </div>

            <aside className="flex flex-col gap-3 border-t border-line bg-surface-2 p-4 md:min-h-0 md:overflow-y-auto md:border-t-0">
              <div className="flex flex-col gap-1">
                <span className="text-15 font-semibold text-ink">生效预览</span>
                {preview ? (
                  <p className="text-13 text-ink-2">
                    工具 {preview.tools} · 目录 {preview.fs} · 仓库 {preview.repos} · 网络{' '}
                    {preview.network} · 凭证 {preview.secrets} · 技能 {preview.skills}
                  </p>
                ) : null}
              </div>

              {issues.length === 0 ? (
                <p className="text-13 text-ok">✓ 通过部署上限检查</p>
              ) : (
                <ul className="flex flex-col gap-1.5">
                  {issues.map((issue) => (
                    <li
                      key={issue.text}
                      className={`text-13 ${issue.level === 'error' ? 'text-bad' : 'text-warn'}`}
                    >
                      {issue.level === 'error' ? '✕' : '!'} {issue.text}
                    </li>
                  ))}
                </ul>
              )}

              <div className="rounded-[length:var(--radius-control)] border border-line bg-surface px-3 py-2 text-13 leading-5 text-ink-3">
                <p className="[overflow-wrap:anywhere]">
                  目录：{draft.form.fs.map((rule) => `${rule.root}(${rule.mode})`).join('、') || '（无）'}
                </p>
                <p className="[overflow-wrap:anywhere]">
                  仓库：
                  {draft.form.repos
                    .filter((repo) => repo.remote.trim())
                    .map(
                      (repo) =>
                        `${repo.remote}[${repo.actions.join('/')}]${
                          repo.credentialSecret ? ` ← ${repo.credentialSecret}` : ' ← 无凭证'
                        }`,
                    )
                    .join('、') || '（无）'}
                </p>
                <p className="mt-1">
                  启用开关当前是
                  <span className={draft.form.enabled ? 'text-ok' : 'text-ink-2'}>
                    {draft.form.enabled ? '开' : '关'}
                  </span>
                  ；保存后仍在列表里可随时停用。
                </p>
              </div>
            </aside>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line px-4 py-3">
            <span className="text-13 text-ink-3">
              服务端保存时会按部署上限再校验一次；凭证值不进令牌。
            </span>
            <div className="flex items-center gap-2">
              <Button type="button" variant="ghost" onClick={() => setDraft(null)}>
                取消
              </Button>
              <Button
                type="button"
                variant="primary"
                disabled={busy || blocked}
                onClick={() => void save()}
              >
                {busy ? '保存中…' : '保存'}
              </Button>
            </div>
          </div>
        </Modal>
      ) : null}

      {credentialOpen ? (
        <WorkTokenCredentialDialog
          onClose={() => setCredentialOpen(false)}
          onSaved={(name) => {
            setCredentialOpen(false)
            setNotice('凭证已写入 secrets.yaml 并登记，可直接被令牌引用')
            // 「保存并引用」：落盘后顺手勾进当前令牌，用户不用再找一遍。
            setDraft((prev) =>
              prev && !prev.form.secrets.includes(name)
                ? { ...prev, form: { ...prev.form, secrets: [...prev.form.secrets, name] } }
                : prev,
            )
            void reload()
          }}
        />
      ) : null}
    </section>
  )
}

/** 启用状态 + 到期日：表格与手机卡片共用，避免两处文案漂移。 */
function TokenStatus({ token }: { token: WorkTokenSummary }) {
  return (
    <>
      <span className={token.enabled ? 'text-ok' : 'text-ink-3'}>
        {token.enabled ? '启用' : '禁用'}
      </span>
      {token.expires_at ? (
        <span className="block text-ink-3">至 {token.expires_at.slice(0, 10)}</span>
      ) : null}
    </>
  )
}

/** 行内操作：手机端也照样排成一行，不再被表格宽度挤到屏幕外。 */
function TokenActions({
  token,
  onEdit,
  onDuplicate,
  onToggle,
  onRemove,
}: {
  token: WorkTokenSummary
  onEdit: () => void
  onDuplicate: () => void
  onToggle: () => void
  onRemove: () => void
}) {
  return (
    <div className="flex flex-wrap items-center justify-start gap-1 md:justify-end">
      <button
        type="button"
        className="rounded px-1.5 py-1 text-13 text-accent hover:bg-surface-2"
        onClick={onEdit}
      >
        编辑
      </button>
      <button
        type="button"
        className="rounded px-1.5 py-1 text-13 text-ink-2 hover:bg-surface-2"
        onClick={onDuplicate}
      >
        复制
      </button>
      <button
        type="button"
        className="rounded px-1.5 py-1 text-13 text-ink-2 hover:bg-surface-2"
        onClick={onToggle}
      >
        {token.enabled ? '禁用' : '启用'}
      </button>
      <button
        type="button"
        className="rounded px-1.5 py-1 text-13 text-bad hover:bg-surface-2"
        onClick={onRemove}
      >
        删除
      </button>
    </div>
  )
}

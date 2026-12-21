import { useEffect, useState } from 'react'

import { api } from '../../api/client'
import type { Project, ProjectSandboxPolicy } from '../../api/types'
import { Button } from '../../components/Button'
import type { ApprovalMode, Draft, SandboxMode } from './projectSandboxDraft'
import { APPROVAL_RANK, SANDBOX_RANK, draftFrom, lines, toPayload } from './projectSandboxDraft'

interface ProjectSandboxDialogProps {
  project: Project
  onClose: () => void
  /** 保存成功后通知外部（例如让侧栏重新拉项目列表）。 */
  onSaved?: () => void
}

const SANDBOX_LABEL: Record<SandboxMode, string> = {
  bwrap: 'bwrap（只读根 + 工作区可写）',
  auto: 'auto（Linux 自动用 bwrap）',
  none: 'none（不套沙箱，不建议）',
}

const APPROVAL_LABEL: Record<ApprovalMode, string> = {
  always: 'always（全问）',
  manual: 'manual（按工具定义）',
  partition: 'partition（白名单外全问）',
  auto: 'auto（全不问）',
}

/**
 * 项目沙箱权限：每个项目一份覆盖，只能比全局更严。
 *
 * 界面上的三态是重点——「继承」和「明确设成某个值」必须分得开，
 * 否则项目会在部署方改全局之后仍然钉着旧值。
 */
export function ProjectSandboxDialog({ project, onClose, onSaved }: ProjectSandboxDialogProps) {
  const [policy, setPolicy] = useState<ProjectSandboxPolicy | null>(null)
  const [draft, setDraft] = useState<Draft | null>(null)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    api
      .getProjectSandbox(project.id)
      .then((data) => {
        if (cancelled) return
        setPolicy(data)
        setDraft(draftFrom(data))
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '读取项目沙箱配置失败')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [project.id])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  const save = async () => {
    if (!draft || loading || saving) return
    setSaving(true)
    setError(null)
    setSaved(false)
    try {
      const data = await api.putProjectSandbox(project.id, toPayload(draft))
      setPolicy(data)
      setDraft(draftFrom(data))
      setSaved(true)
      onSaved?.()
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存项目沙箱配置失败')
    } finally {
      setSaving(false)
    }
  }

  const inherited = policy?.inherited
  const allowRelax = policy?.allow_relax ?? false

  /** 只在「比全局更严」的方向给出选项；放宽的选项只有部署方开门后才存在。 */
  const sandboxOptions = (): SandboxMode[] => {
    const base = (inherited?.bash_sandbox ?? 'auto') as SandboxMode
    const all: SandboxMode[] = ['bwrap', 'auto', 'none']
    return allowRelax
      ? all
      : all.filter((mode) => SANDBOX_RANK[mode] >= SANDBOX_RANK[base])
  }

  const approvalOptions = (): ApprovalMode[] => {
    const base = (inherited?.approval_mode ?? 'manual') as ApprovalMode
    const all: ApprovalMode[] = ['always', 'manual', 'partition', 'auto']
    return allowRelax ? all : all.filter((mode) => APPROVAL_RANK[mode] >= APPROVAL_RANK[base])
  }

  const update = (patch: Partial<Draft>) => {
    setDraft((current) => (current ? { ...current, ...patch } : current))
    setSaved(false)
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center px-4">
      <button
        type="button"
        aria-label="关闭"
        onClick={onClose}
        className="absolute inset-0 bg-black/30"
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-label={`${project.name} 的沙箱权限`}
        className="relative flex max-h-[86vh] w-full max-w-[600px] flex-col overflow-y-auto rounded-[var(--radius-card)] border border-line bg-surface p-5 shadow-pop"
      >
        <h2 className="text-15 font-semibold text-ink">
          项目沙箱权限
          <span className="ml-2 text-13 font-normal text-ink-3">{project.name}</span>
        </h2>
        <p className="mt-1 text-[11px] leading-relaxed text-ink-3">
          只对属于这个项目的会话生效。留「继承全局」就跟随设置页的全局值；
          {allowRelax ? '部署方已允许项目放宽边界。' : '项目只能比全局更严，不能放宽。'}
        </p>

        {loading ? <p className="mt-4 text-13 text-ink-3">读取中…</p> : null}

        {draft && inherited ? (
          <div className="mt-4 space-y-5">
            <section>
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-13 font-medium text-ink">bash 沙箱模式</h3>
                <span className="tnum text-[11px] text-ink-3">全局：{inherited.bash_sandbox}</span>
              </div>
              <select
                value={draft.sandbox}
                disabled={saving}
                onChange={(event) =>
                  update({ sandbox: event.target.value as Draft['sandbox'] })
                }
                className="mt-1.5 w-full rounded-[var(--radius-control)] border border-line-strong bg-surface px-2.5 py-1.5 text-13 text-ink focus:outline-none disabled:opacity-60"
              >
                <option value="">继承全局（{inherited.bash_sandbox}）</option>
                {sandboxOptions().map((mode) => (
                  <option key={mode} value={mode}>
                    {SANDBOX_LABEL[mode]}
                  </option>
                ))}
              </select>
            </section>

            <section>
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-13 font-medium text-ink">沙箱内允许出网</h3>
                <span className="tnum text-[11px] text-ink-3">
                  全局：{inherited.sandbox_network ? '允许' : '禁止'}
                </span>
              </div>
              <select
                value={draft.network === null ? '' : draft.network ? 'on' : 'off'}
                disabled={saving}
                onChange={(event) => {
                  const raw = event.target.value
                  update({ network: raw === '' ? null : raw === 'on' })
                }}
                className="mt-1.5 w-full rounded-[var(--radius-control)] border border-line-strong bg-surface px-2.5 py-1.5 text-13 text-ink focus:outline-none disabled:opacity-60"
              >
                <option value="">
                  继承全局（{inherited.sandbox_network ? '允许' : '禁止'}）
                </option>
                <option value="off">禁止出网（更严）</option>
                {allowRelax || inherited.sandbox_network ? (
                  <option value="on">允许出网</option>
                ) : null}
              </select>
            </section>

            <section>
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-13 font-medium text-ink">工具审批模式</h3>
                <span className="tnum text-[11px] text-ink-3">全局：{inherited.approval_mode}</span>
              </div>
              <select
                value={draft.approval}
                disabled={saving}
                onChange={(event) =>
                  update({ approval: event.target.value as Draft['approval'] })
                }
                className="mt-1.5 w-full rounded-[var(--radius-control)] border border-line-strong bg-surface px-2.5 py-1.5 text-13 text-ink focus:outline-none disabled:opacity-60"
              >
                <option value="">继承全局（{inherited.approval_mode}）</option>
                {approvalOptions().map((mode) => (
                  <option key={mode} value={mode}>
                    {APPROVAL_LABEL[mode]}
                  </option>
                ))}
              </select>
            </section>

            <section>
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-13 font-medium text-ink">放行白名单</h3>
                <span className="tnum text-[11px] text-ink-3">
                  全局：{inherited.auto_approve.length} 条
                </span>
              </div>
              <p className="mt-0.5 text-[11px] text-ink-3">
                partition 模式下不用问的工具名，一行一个（支持 <code>mcp__*</code> 通配）。
                只能比全局更少；留空 = 继承全局。
              </p>
              <textarea
                value={draft.autoApprove}
                disabled={saving}
                onChange={(event) => update({ autoApprove: event.target.value })}
                spellCheck={false}
                rows={3}
                placeholder={inherited.auto_approve.join('\n') || '（全局没有放行项）'}
                className="mt-1.5 w-full resize-y rounded-[var(--radius-control)] border border-line-strong bg-surface px-2.5 py-1.5 font-mono text-12 text-ink focus:outline-none disabled:opacity-60"
              />
            </section>

            <section>
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-13 font-medium text-ink">额外遮蔽路径</h3>
                <span className="tnum text-[11px] text-ink-3">
                  全局：{inherited.secret_masks.length} 条
                </span>
              </div>
              <p className="mt-0.5 text-[11px] text-ink-3">
                bash 里看不到的宿主路径，一行一个（必须是绝对路径且存在）。
                只能比全局更多；留空 = 只遮蔽全局那些。
              </p>
              <textarea
                value={draft.secretMasks}
                disabled={saving}
                onChange={(event) => update({ secretMasks: event.target.value })}
                spellCheck={false}
                rows={3}
                placeholder={'/srv/other-instance/data'}
                className="mt-1.5 w-full resize-y rounded-[var(--radius-control)] border border-line-strong bg-surface px-2.5 py-1.5 font-mono text-12 text-ink focus:outline-none disabled:opacity-60"
              />
            </section>

            <section>
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-13 font-medium text-ink">额外可访问目录</h3>
                <span className="tnum text-[11px] text-ink-3">
                  当前：{(draft.extraReadRoots ? lines(draft.extraReadRoots).length : 0) +
                    (draft.extraWriteRoots ? lines(draft.extraWriteRoots).length : 0)}{' '}
                  个
                </span>
              </div>
              <p className="mt-0.5 text-[11px] leading-relaxed text-ink-3">
                除会话工作区之外，这个项目还能读写的目录（必须是绝对路径、真实存在的目录，
                且要在部署方 <code>agent.allowed_roots</code> 范围内）。一行一个。
                授权额外目录属于<strong className="font-medium text-ink-2">放宽</strong>
                {allowRelax ? '，当前已允许。' : '，需要部署方打开 allow_project_relax 才能保存。'}
              </p>

              <label className="mt-2 block text-[11px] font-medium text-ink-2">
                只读目录
              </label>
              <textarea
                value={draft.extraReadRoots}
                disabled={saving}
                onChange={(event) => update({ extraReadRoots: event.target.value })}
                spellCheck={false}
                rows={2}
                placeholder={'/srv/shared-docs'}
                aria-label="额外只读目录"
                className="mt-1 w-full resize-y rounded-[var(--radius-control)] border border-line-strong bg-surface px-2.5 py-1.5 font-mono text-12 text-ink focus:outline-none disabled:opacity-60"
              />
              <p className="mt-1 text-[11px] text-ink-3">
                只读：文件工具能 <code>read</code>/<code>grep</code>，bash 里也能看，但写不进去。
              </p>

              <label className="mt-2.5 block text-[11px] font-medium text-ink-2">
                可写目录
              </label>
              <textarea
                value={draft.extraWriteRoots}
                disabled={saving}
                onChange={(event) => update({ extraWriteRoots: event.target.value })}
                spellCheck={false}
                rows={2}
                placeholder={'/srv/project-cache'}
                aria-label="额外可写目录"
                className="mt-1 w-full resize-y rounded-[var(--radius-control)] border border-line-strong bg-surface px-2.5 py-1.5 font-mono text-12 text-ink focus:outline-none disabled:opacity-60"
              />
              <p className="mt-1 text-[11px] text-ink-3">
                可写目录隐含可读；落在「额外遮蔽路径」里的目录会被遮蔽，不会被这里打开。
              </p>
            </section>

            {!allowRelax ? (
              <p className="text-[11px] leading-relaxed text-ink-3">
                想收紧某一项（例如让这个项目断网、别的项目照常）随时可以；
                想放宽（含授权额外目录）要部署方在{' '}
                <code>agent.allow_project_relax</code> 里显式打开。
              </p>
            ) : null}
          </div>
        ) : null}

        {error ? <p className="mt-3 text-13 text-bad">{error}</p> : null}
        {saved ? (
          <p className="mt-3 text-13 text-ok">已保存，下一轮工具调用立即生效。</p>
        ) : null}

        <div className="mt-4 flex items-center justify-between gap-2">
          <Button
            variant="ghost"
            size="sm"
            disabled={loading || saving || !draft}
            onClick={() => {
              if (!policy) return
              setDraft(draftFrom({ ...policy, overrides: {} }))
              setSaved(false)
            }}
            title="清空所有覆盖，全部继承全局"
          >
            全部继承
          </Button>
          <div className="flex items-center gap-2">
            <Button variant="ghost" size="sm" onClick={onClose}>
              关闭
            </Button>
            <Button
              variant="primary"
              size="sm"
              disabled={loading || saving || !draft}
              onClick={() => void save()}
            >
              {saving ? '保存中…' : '保存'}
            </Button>
          </div>
        </div>
      </div>
    </div>
  )
}

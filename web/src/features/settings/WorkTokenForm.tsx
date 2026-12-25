import { useMemo, useState } from 'react'

import type { WorkTokenOptions } from '../../api/types'
import { Button } from '../../components/Button'
import { platformLabel } from './WorkTokenCredentialDialog'
import {
  ALWAYS_ALLOWED_TOOLS,
  FALLBACK_TOOL_GROUPS,
  formToGrants,
  groupTools,
  splitTokens,
  type NetworkMode,
  type RepoAction,
  type WorkTokenForm,
} from './workTokenDraft'

const INPUT =
  'h-8 w-full rounded-[length:var(--radius-control)] border border-line-strong bg-surface px-2 text-13 text-ink placeholder:text-ink-3 focus:outline-none'
const MONO = `${INPUT} font-mono`
const CHIP = 'rounded-full border px-3 py-1 text-13'
/** 工具名是标识符：不许在词中间折行（`job_output` 拆成两行很难读）。 */
const TOOL_CHIP = `${CHIP} whitespace-nowrap`
const SECTION = 'flex flex-col gap-3 rounded-[var(--radius-card)] border border-line bg-surface p-4'
const LEGEND = 'text-15 font-semibold text-ink'
const HINT = 'text-13 text-ink-3'

/** 一组工具 chip：勾选进 `tools.allow`，取消即是「不授权」。 */
function ToolGroupChips({
  label,
  risky,
  tools,
  selected,
  alwaysOn,
  disabled,
  onToggle,
}: {
  label: string
  risky?: boolean
  tools: string[]
  selected: string[]
  /** 后端常开的工具（`ask_user`）：显示为已勾选且不可取消。 */
  alwaysOn: string[]
  disabled?: boolean
  onToggle: (tool: string) => void
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex items-center gap-2">
        <span className="text-13 font-medium text-ink-2">{label}</span>
        {risky ? <span className="text-13 text-warn">⚠ 高风险</span> : null}
      </div>
      <div className="flex flex-wrap gap-1.5">
        {tools.map((tool) => {
          const on = selected.includes(tool) || alwaysOn.includes(tool)
          const locked = alwaysOn.includes(tool)
          return (
            <button
              key={tool}
              type="button"
              aria-pressed={on}
              disabled={disabled || locked}
              title={locked ? '该工具不受令牌限制，始终可用' : undefined}
              className={`${TOOL_CHIP} font-mono ${
                on
                  ? 'border-accent bg-accent-soft text-ink'
                  : 'border-line text-ink-2 hover:bg-surface-2'
              } ${locked ? 'cursor-default opacity-70' : ''}`}
              onClick={() => onToggle(tool)}
            >
              {tool}
            </button>
          )
        })}
      </div>
    </div>
  )
}

/** 目录行：路径下拉（来自 allowed_roots）+ 只读/读写分段控件。 */
function FsRow({
  rule,
  options,
  onChange,
  onRemove,
}: {
  rule: WorkTokenForm['fs'][number]
  options: WorkTokenOptions | null
  onChange: (patch: Partial<WorkTokenForm['fs'][number]>) => void
  onRemove: () => void
}) {
  const roots = options?.roots ?? []
  const rootInfo = roots.find((item) => item.path === rule.root)
  const known = rule.root === '$workspace' || rule.root === '$project' || rootInfo !== undefined
  return (
    <div className="flex flex-col gap-1.5 rounded-[length:var(--radius-control)] border border-line p-2 sm:flex-row sm:items-center">
      <div className="min-w-0 flex-1">
        <input
          className={MONO}
          aria-label="目录路径"
          spellCheck={false}
          placeholder="$workspace"
          value={rule.root}
          onChange={(event) => onChange({ root: event.target.value })}
        />
        {!known ? (
          <p className="mt-0.5 text-13 text-bad">不在 allowed_roots 内，保存会被拒绝</p>
        ) : null}
        {rootInfo?.readonly ? (
          <p className="mt-0.5 text-13 text-warn">
            部署把 {rootInfo.label || rootInfo.path} 标记为只读，保存 rw 会被拒绝
          </p>
        ) : null}
        {rootInfo && !rootInfo.readonly && !rootInfo.writable ? (
          <p className="mt-0.5 text-13 text-ink-3">当前用户对该目录没有写权限，选读写会在运行时失败</p>
        ) : null}
      </div>
      <div className="flex items-center gap-1.5">
        <div className="flex overflow-hidden rounded-full border border-line">
          {(['ro', 'rw'] as const).map((mode) => (
            <button
              key={mode}
              type="button"
              aria-pressed={rule.mode === mode}
              disabled={mode === 'rw' && rootInfo?.readonly === true}
              className={`px-3 py-1 text-13 ${
                rule.mode === mode ? 'bg-selected text-ink' : 'text-ink-2 hover:bg-surface-2'
              } disabled:cursor-not-allowed disabled:opacity-40`}
              onClick={() => onChange({ mode })}
            >
              {mode === 'ro' ? '只读' : '读写'}
            </button>
          ))}
        </div>
        <Button size="sm" variant="ghost" onClick={onRemove}>
          移除
        </Button>
      </div>
    </div>
  )
}

/** 仓库行：remote + 读/推送 + 分支模式 + 凭证下拉。 */
function RepoRow({
  rule,
  options,
  onChange,
  onRemove,
  onAddCredential,
}: {
  rule: WorkTokenForm['repos'][number]
  options: WorkTokenOptions | null
  onChange: (patch: Partial<WorkTokenForm['repos'][number]>) => void
  onRemove: () => void
  onAddCredential: () => void
}) {
  const credentials = options?.credentials ?? []
  const toggleAction = (action: RepoAction) => {
    const next = rule.actions.includes(action)
      ? rule.actions.filter((item) => item !== action)
      : [...rule.actions, action]
    onChange({ actions: next.length > 0 ? next : ['read'] })
  }
  return (
    <div className="flex flex-col gap-2 rounded-[length:var(--radius-control)] border border-line p-2">
      <div className="flex flex-col gap-1.5 sm:flex-row sm:items-center">
        <input
          className={MONO}
          aria-label="仓库 remote"
          spellCheck={false}
          placeholder="github.com/acme/widgets 或 git@github.com:acme/widgets.git"
          value={rule.remote}
          onChange={(event) => onChange({ remote: event.target.value })}
        />
        <div className="flex shrink-0 items-center gap-1.5">
          <div className="flex overflow-hidden rounded-full border border-line">
            {(['read', 'push'] as const).map((action) => (
              <button
                key={action}
                type="button"
                aria-pressed={rule.actions.includes(action)}
                className={`px-3 py-1 text-13 ${
                  rule.actions.includes(action)
                    ? 'bg-selected text-ink'
                    : 'text-ink-2 hover:bg-surface-2'
                }`}
                onClick={() => toggleAction(action)}
              >
                {action === 'read' ? '读' : '推送'}
              </button>
            ))}
          </div>
          <Button size="sm" variant="ghost" onClick={onRemove}>
            移除
          </Button>
        </div>
      </div>
      <div className="grid gap-1.5 sm:grid-cols-2">
        <label className="flex flex-col gap-1 text-13 text-ink-3">
          分支模式（逗号分隔，支持通配）
          <input
            className={MONO}
            spellCheck={false}
            placeholder="feat/*, fix/*"
            value={rule.branches.join(', ')}
            onChange={(event) => onChange({ branches: splitTokens(event.target.value) })}
          />
        </label>
        <div className="flex flex-col gap-1 text-13 text-ink-3">
          <span>凭证（只存名字）</span>
          <div className="flex items-center gap-1.5">
            <select
              className={INPUT}
              aria-label="凭证（只存名字）"
              value={rule.credentialSecret}
              onChange={(event) => onChange({ credentialSecret: event.target.value })}
            >
              <option value="">（不配凭证）</option>
              {credentials.map((item) => (
                <option key={item.name} value={item.name}>
                  {item.name}
                  {item.configured ? '' : '（未填值）'}
                </option>
              ))}
              {rule.credentialSecret &&
              !credentials.some((item) => item.name === rule.credentialSecret) ? (
                <option value={rule.credentialSecret}>
                  {rule.credentialSecret}（不在白名单）
                </option>
              ) : null}
            </select>
            <Button size="sm" variant="ghost" onClick={onAddCredential}>
              添加
            </Button>
          </div>
        </div>
      </div>
      {rule.actions.includes('push') && !rule.credentialSecret ? (
        <p className="text-13 text-warn">允许推送但没选凭证：推送会因缺凭据失败。</p>
      ) : null}
    </div>
  )
}

/**
 * 工作令牌表单：六段式 + 右侧实时预览。
 *
 * 唯一的编辑面；JSON 只在「高级」里以只读镜像出现（外加一个显式的
 * 「以 JSON 为准」逃生口），避免回到手写 JSON 的体验。
 */
export function WorkTokenFormBody({
  form,
  options,
  onChange,
  onRequestCredential,
}: {
  form: WorkTokenForm
  options: WorkTokenOptions | null
  onChange: (patch: Partial<WorkTokenForm>) => void
  onRequestCredential: () => void
}) {
  const [advanced, setAdvanced] = useState(false)
  const groups = useMemo(() => {
    const names = options?.tools?.length ? options.tools : []
    return names.length > 0 ? groupTools(names, options) : FALLBACK_TOOL_GROUPS
  }, [options])
  const riskyTools = useMemo(() => new Set(options?.high_risk_tools ?? []), [options])
  const credentials = options?.credentials ?? []
  const selectableTools = useMemo(() => {
    const out: string[] = []
    for (const group of groups) {
      for (const tool of group.tools) {
        if (!ALWAYS_ALLOWED_TOOLS.includes(tool) && !out.includes(tool)) out.push(tool)
      }
    }
    return out
  }, [groups])
  // 计数与页面上的 chip 同口径：可选工具 + 常开工具（ask_user 一直显示为已启用）。
  const totalTools = selectableTools.length + ALWAYS_ALLOWED_TOOLS.length
  const enabledCount =
    selectableTools.filter((tool) => form.toolsAllow.includes(tool)).length +
    ALWAYS_ALLOWED_TOOLS.length

  const toggleTool = (tool: string) => {
    const on = form.toolsAllow.includes(tool)
    onChange({
      toolsAllow: on
        ? form.toolsAllow.filter((item) => item !== tool)
        : [...form.toolsAllow, tool],
      toolsDeny: form.toolsDeny.filter((item) => item !== tool),
    })
  }

  const selectAllTools = () => {
    // 全选只作用于当前可点的工具；常开的 ask_user 不进 allow。
    // 同时把被显式 deny 的同名工具放出来，否则勾了也不会生效。
    onChange({
      toolsAllow: [...selectableTools],
      toolsDeny: form.toolsDeny.filter((tool) => !selectableTools.includes(tool)),
    })
  }

  const clearAllTools = () => {
    onChange({ toolsAllow: [] })
  }

  return (
    <div className="flex flex-col gap-3">
      {/* ① 基本信息 */}
      <section className={SECTION}>
        <h4 className={LEGEND}>① 基本信息</h4>
        <div className="grid gap-2 sm:grid-cols-2">
          <label className="flex flex-col gap-1 text-13 text-ink-2">
            名称
            <input
              className={INPUT}
              value={form.name}
              maxLength={64}
              onChange={(event) => onChange({ name: event.target.value })}
            />
          </label>
          <label className="flex flex-col gap-1 text-13 text-ink-2">
            过期时间（可选）
            <input
              className={INPUT}
              type="datetime-local"
              value={form.expiresAt}
              onChange={(event) => onChange({ expiresAt: event.target.value })}
            />
          </label>
        </div>
        <label className="flex flex-col gap-1 text-13 text-ink-2">
          描述
          <input
            className={INPUT}
            value={form.description}
            maxLength={500}
            onChange={(event) => onChange({ description: event.target.value })}
          />
        </label>
        <label className="flex items-center gap-2 text-13 text-ink-2">
          <input
            type="checkbox"
            aria-label="启用"
            checked={form.enabled}
            onChange={(event) => onChange({ enabled: event.target.checked })}
          />
          启用
          <span className={HINT}>新建默认禁用：核对下面的预览再启用更安全。</span>
        </label>
      </section>

      {/* ② 代码托管与凭证 */}
      <section className={SECTION}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h4 className={LEGEND}>② 代码托管与凭证</h4>
          <Button size="sm" aria-label="添加凭证" onClick={onRequestCredential}>
            添加凭证
          </Button>
        </div>
        <p className={HINT}>
          凭证值写进部署的 secrets.yaml（0600），令牌里只保存名字；值永不回显。
        </p>
        {credentials.length === 0 ? (
          <p className={HINT}>
            {(options?.grantable_secrets ?? []).some((pattern) => pattern.includes('*'))
              ? `部署开放了前缀 ${(options?.grantable_secrets ?? [])
                  .filter((pattern) => pattern.includes('*'))
                  .join('、')}：点「添加凭证」自己命名并填值即可。`
              : '部署还没开放任何可授权凭证。让运维在 authz.grantable_secrets 里加一条（可用通配，如 github_pat_*）。'}
          </p>
        ) : (
          <div className="flex flex-wrap gap-1.5">
            {credentials.map((item) => {
              const used =
                form.secrets.includes(item.name) ||
                form.repos.some((repo) => repo.credentialSecret === item.name)
              return (
                <button
                  key={item.name}
                  type="button"
                  aria-pressed={used}
                  className={`${CHIP} flex max-w-full items-center gap-1.5 ${
                    used
                      ? 'border-accent bg-accent-soft text-ink'
                      : 'border-line text-ink-2 hover:bg-surface-2'
                  }`}
                  title={`${platformLabel(item.platform)} · ${item.kind} · ${item.configured ? '已填值' : '未填值'}`}
                  onClick={() =>
                    onChange({
                      secrets: used
                        ? form.secrets.filter((name) => name !== item.name)
                        : [...form.secrets, item.name],
                    })
                  }
                >
                  <span className="min-w-0 font-mono [overflow-wrap:anywhere]">{item.name}</span>
                  <span className={item.configured ? 'text-ok' : 'text-warn'}>
                    {item.configured ? '✓' : '未填值'}
                  </span>
                </button>
              )
            })}
          </div>
        )}
        {credentials.length > 0 ? (
          <p className={HINT}>
            选中 = 允许该会话使用这把凭证（写进 grants.secrets）；仓库那一行用的是同一个名字。
          </p>
        ) : null}
      </section>

      {/* ③ 工具 */}
      <section className={SECTION}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h4 className={LEGEND}>③ 允许的工具</h4>
          <div className="flex flex-wrap items-center gap-1.5">
            <span className={HINT}>{`已启用 ${enabledCount} / 共 ${totalTools} 个`}</span>
            <Button size="sm" variant="ghost" aria-label="全选工具" onClick={selectAllTools}>
              全选
            </Button>
            <Button size="sm" variant="ghost" aria-label="全部取消工具" onClick={clearAllTools}>
              全部取消
            </Button>
          </div>
        </div>
        <p className={HINT}>
          默认全开，取消勾选即排除：新建令牌默认允许所有工具，不需要的取消勾选即可（ask_user
          不受令牌限制，始终可用）。
        </p>
        {groups.map((group) => (
          <ToolGroupChips
            key={group.id}
            label={group.label}
            risky={group.risky || group.tools.some((tool) => riskyTools.has(tool))}
            tools={group.tools}
            selected={form.toolsAllow}
            alwaysOn={ALWAYS_ALLOWED_TOOLS}
            onToggle={toggleTool}
          />
        ))}
        <ToolGroupChips
          label="始终可用（不受令牌限制）"
          tools={ALWAYS_ALLOWED_TOOLS}
          selected={[]}
          alwaysOn={ALWAYS_ALLOWED_TOOLS}
          onToggle={() => undefined}
        />
      </section>

      {/* ④ 可访问目录 */}
      <section className={SECTION}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h4 className={LEGEND}>④ 可访问目录</h4>
          <div className="flex gap-1.5">
            <Button
              size="sm"
              onClick={() => onChange({ fs: [...form.fs, { root: '$workspace', mode: 'ro' }] })}
            >
              添加目录
            </Button>
          </div>
        </div>
        <div className="flex flex-wrap gap-1.5">
          {(['$workspace', '$project'] as const).map((root) => {
            const index = form.fs.findIndex((rule) => rule.root === root)
            const present = index >= 0
            return (
              <button
                key={root}
                type="button"
                aria-pressed={present}
                className={`${CHIP} font-mono ${
                  present
                    ? 'border-accent bg-accent-soft text-ink'
                    : 'border-line text-ink-2 hover:bg-surface-2'
                }`}
                onClick={() =>
                  onChange({
                    fs: present
                      ? form.fs.filter((rule) => rule.root !== root)
                      : [...form.fs, { root, mode: 'rw' as const }],
                  })
                }
              >
                {root}
              </button>
            )
          })}
          {(options?.roots ?? []).map((root) => {
            const present = form.fs.some((rule) => rule.root === root.path)
            const hint = root.readonly
              ? '部署标记为只读'
              : root.writable
                ? '可读写'
                : '当前用户不可写（建议只读）'
            return (
              <button
                key={root.path}
                type="button"
                aria-pressed={present}
                title={`${root.path} · ${hint}`}
                className={`${CHIP} font-mono ${
                  present
                    ? 'border-accent bg-accent-soft text-ink'
                    : 'border-line text-ink-2 hover:bg-surface-2'
                }`}
                onClick={() =>
                  onChange({
                    fs: present
                      ? form.fs.filter((rule) => rule.root !== root.path)
                      : [
                          ...form.fs,
                          { root: root.path, mode: root.readonly ? ('ro' as const) : ('rw' as const) },
                        ],
                  })
                }
              >
                {root.label || root.path}
              </button>
            )
          })}
        </div>
        <div className="flex flex-col gap-1.5">
          {form.fs.map((rule, index) => (
            <FsRow
              // 用下标当 key：路径是可编辑的，用 root 当 key 会在每次输入时重建
              // 组件，输入框立刻丢焦点。
              key={index}
              rule={rule}
              options={options}
              onChange={(patch) =>
                onChange({
                  fs: form.fs.map((item, i) => (i === index ? { ...item, ...patch } : item)),
                })
              }
              onRemove={() => onChange({ fs: form.fs.filter((_, i) => i !== index) })}
            />
          ))}
          {form.fs.length === 0 ? <p className={HINT}>还没授权目录：agent 读写不了文件。</p> : null}
        </div>
      </section>

      {/* ⑤ 仓库与分支 */}
      <section className={SECTION}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h4 className={LEGEND}>⑤ 仓库与分支</h4>
          <Button
            size="sm"
            onClick={() =>
              onChange({
                repos: [
                  ...form.repos,
                  { remote: '', actions: ['read'], branches: [], credentialSecret: '' },
                ],
              })
            }
          >
            添加仓库
          </Button>
        </div>
        <div className="flex flex-col gap-1.5">
          {form.repos.map((rule, index) => (
            <RepoRow
              key={index}
              rule={rule}
              options={options}
              onChange={(patch) =>
                onChange({
                  repos: form.repos.map((item, i) => (i === index ? { ...item, ...patch } : item)),
                })
              }
              onRemove={() => onChange({ repos: form.repos.filter((_, i) => i !== index) })}
              onAddCredential={onRequestCredential}
            />
          ))}
          {form.repos.length === 0 ? <p className={HINT}>没有仓库规则：git_push / git_sync 会被拒绝。</p> : null}
        </div>
      </section>

      {/* ⑥ 网络 */}
      <section className={SECTION}>
        <h4 className={LEGEND}>⑥ 网络</h4>
        <div className="flex flex-wrap gap-1.5">
          {[
            { id: 'none' as NetworkMode, label: '禁止出网' },
            { id: 'allowlist' as NetworkMode, label: '白名单' },
            { id: 'any' as NetworkMode, label: '任意域名' },
          ].map((item) => (
            <button
              key={item.id}
              type="button"
              aria-pressed={form.networkMode === item.id}
              className={`${CHIP} ${
                form.networkMode === item.id
                  ? 'border-accent bg-accent-soft text-ink'
                  : 'border-line text-ink-2 hover:bg-surface-2'
              }`}
              onClick={() => onChange({ networkMode: item.id })}
            >
              {item.label}
            </button>
          ))}
        </div>
        {form.networkMode === 'allowlist' ? (
          <label className="flex flex-col gap-1 text-13 text-ink-2">
            host 白名单（逗号分隔，支持 *.example.com）
            <input
              className={MONO}
              spellCheck={false}
              placeholder="api.github.com, *.openai.com"
              value={form.networkHosts.join(', ')}
              onChange={(event) => onChange({ networkHosts: splitTokens(event.target.value) })}
            />
          </label>
        ) : null}
        {form.networkMode === 'any' ? (
          <p className="text-13 text-warn">
            任意域名等于放弃出网收口；部署若关了 sandbox_network，这里也不会生效。
          </p>
        ) : null}
      </section>

      {/* 高级 */}
      <section className={SECTION}>
        <button
          type="button"
          className="flex items-center justify-between text-left"
          aria-expanded={advanced}
          onClick={() => setAdvanced((prev) => !prev)}
        >
          <span className={LEGEND}>高级：limits / 技能 / JSON 镜像</span>
          <span className="text-13 text-ink-3">{advanced ? '收起' : '展开'}</span>
        </button>
        {advanced ? (
          <div className="flex flex-col gap-2">
            <label className="flex flex-col gap-1 text-13 text-ink-2">
              显式禁用工具（逗号分隔，支持通配；优先级高于上面的勾选）
              <input
                className={MONO}
                spellCheck={false}
                placeholder="git_push, web_*"
                value={form.toolsDeny.join(', ')}
                onChange={(event) => onChange({ toolsDeny: splitTokens(event.target.value) })}
              />
            </label>
            <label className="flex flex-col gap-1 text-13 text-ink-2">
              技能白名单（逗号分隔；留空 = 不限制）
              <input
                className={MONO}
                spellCheck={false}
                placeholder="ade-ui, ade-test"
                value={form.skills.join(', ')}
                onChange={(event) => onChange({ skills: splitTokens(event.target.value) })}
              />
            </label>
            <p className={HINT}>
              只读镜像，用来核对保存出去的内容；要改请用上面的表单，避免两边不一致。
            </p>
            <pre className="max-h-[240px] overflow-auto rounded-[length:var(--radius-control)] border border-line bg-surface-2 p-2 font-mono text-13 text-ink-2">
              {JSON.stringify(formToGrants(form), null, 2)}
            </pre>
          </div>
        ) : null}
      </section>
    </div>
  )
}

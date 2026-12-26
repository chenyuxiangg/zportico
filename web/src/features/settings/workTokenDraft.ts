/**
 * 工作令牌「表单 ↔ grants」的纯函数层。
 *
 * 界面上不再让人手写 grants JSON：表单是唯一编辑面，JSON 只是只读镜像 +
 * 高级逃生口。这里把两侧的转换、校验、摘要集中成纯函数，便于单测
 * （`workTokenDraft.test.ts`），组件只管渲染与交互。
 *
 * 与后端 `plugins/auth_worktoken/authz_grants.py` 的字段一一对应：
 * `version / tools{allow,deny} / fs[{root,mode,include,exclude}] /
 *  repos[{remote,actions,branches,credential_secret}] / network{mode,hosts} /
 *  secrets[] / skills[] / limits{...}`。未知字段原样保留在 `extra` 里，
 * 免得编辑一次就把未来新增的授权项丢掉。
 */
import type { WorkTokenOptions } from '../../api/types'

export type FsMode = 'ro' | 'rw'
export type NetworkMode = 'none' | 'allowlist' | 'any'
export type RepoAction = 'read' | 'push'

export interface FsRule {
  root: string
  mode: FsMode
}

export interface RepoRule {
  remote: string
  actions: RepoAction[]
  branches: string[]
  credentialSecret: string
}

export interface WorkTokenForm {
  name: string
  description: string
  enabled: boolean
  /** `<input type="datetime-local">` 的原值；空串表示不过期。 */
  expiresAt: string
  toolsAllow: string[]
  toolsDeny: string[]
  fs: FsRule[]
  repos: RepoRule[]
  networkMode: NetworkMode
  networkHosts: string[]
  secrets: string[]
  skills: string[]
  /** grants 里本界面不管的字段（limits 等），原样带回。 */
  extra: Record<string, unknown>
}

export interface ToolGroup {
  id: string
  label: string
  /** 组内工具名；服务端没给清单时的兜底。 */
  tools: string[]
  /** 高风险组：标题带警示，勾选要额外确认。 */
  risky?: boolean
}

const KNOWN_TOP_KEYS = new Set([
  'version',
  'tools',
  'fs',
  'repos',
  'network',
  'secrets',
  'skills',
])

/** 服务端没给工具清单时的兜底分组（名字与内置插件一致）。 */
export const FALLBACK_TOOL_GROUPS: ToolGroup[] = [
  {
    id: 'files',
    label: '文件与检索',
    tools: ['read', 'write', 'edit', 'glob', 'grep'],
  },
  {
    id: 'shell',
    label: '命令与任务',
    tools: ['bash', 'job_start', 'job_list', 'job_output', 'job_kill'],
    risky: true,
  },
  {
    id: 'git',
    label: 'Git',
    // git_merge / git_push_main / git_tag 是发布三件套（api.v1 提供，tools.code 不再有
    // ship），和 git_commit/git_sync/git_push 同属 Git 操作，别让它们掉进「其他」。
    tools: [
      'git_commit',
      'git_sync',
      'git_push',
      'git_merge',
      'git_push_main',
      'git_tag',
    ],
  },
  {
    id: 'web',
    label: '网络与技能',
    tools: ['web_search', 'web_fetch'],
  },
]

/** 后端 `_ALWAYS_ALLOWED_TOOLS`：不受令牌限制，界面上标成常开、不可取消。 */
export const ALWAYS_ALLOWED_TOOLS = ['ask_user']

export function emptyForm(): WorkTokenForm {
  return {
    name: '',
    description: '',
    enabled: false,
    expiresAt: '',
    // 新建令牌默认全开（ask_user 常开，不写进 allow）；旧令牌读回时由
    // `grantsToForm` 原样还原，不会经过这里，所以空 allow 不会被补全。
    toolsAllow: defaultToolsAllow(null),
    toolsDeny: [],
    fs: [{ root: '$workspace', mode: 'ro' }],
    repos: [],
    networkMode: 'none',
    networkHosts: [],
    secrets: [],
    skills: [],
    extra: {},
  }
}

const asStringArray = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : []

const asRecord = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}

/** 把后端的 grants（可能是任意历史形状）读成表单。坏值一律降级成空，不抛。 */
export function grantsToForm(grants: Record<string, unknown> | undefined | null): WorkTokenForm {
  const raw = asRecord(grants)
  const tools = asRecord(raw.tools)
  const network = asRecord(raw.network)
  const fs = Array.isArray(raw.fs) ? raw.fs : []
  const repos = Array.isArray(raw.repos) ? raw.repos : []
  const extra: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(raw)) {
    if (!KNOWN_TOP_KEYS.has(key)) extra[key] = value
  }
  return {
    name: '',
    description: '',
    enabled: false,
    expiresAt: '',
    toolsAllow: asStringArray(tools.allow),
    toolsDeny: asStringArray(tools.deny),
    fs: fs.map((item) => {
      const rule = asRecord(item)
      return {
        root: typeof rule.root === 'string' ? rule.root : '',
        mode: rule.mode === 'rw' ? 'rw' : 'ro',
      }
    }),
    repos: repos.map((item) => {
      const rule = asRecord(item)
      const actions = asStringArray(rule.actions).filter(
        (action): action is RepoAction => action === 'read' || action === 'push',
      )
      return {
        remote: typeof rule.remote === 'string' ? rule.remote : '',
        actions: actions.length > 0 ? actions : ['read'],
        branches: asStringArray(rule.branches),
        credentialSecret:
          typeof rule.credential_secret === 'string' ? rule.credential_secret : '',
      }
    }),
    networkMode:
      network.mode === 'any' ? 'any' : network.mode === 'allowlist' ? 'allowlist' : 'none',
    networkHosts: asStringArray(network.hosts),
    secrets: asStringArray(raw.secrets),
    skills: asStringArray(raw.skills),
    extra,
  }
}

const dedupe = (values: string[]): string[] => {
  const out: string[] = []
  for (const raw of values) {
    const text = raw.trim()
    if (text && !out.includes(text)) out.push(text)
  }
  return out
}

/**
 * 新建令牌的默认工具集合：默认全开。
 *
 * - 优先用服务端工具表（某次部署可能关掉了 `bash` / `write`）；
 * - 工具表还没到时退回内置分组的并集，别让新草稿出现空勾选；
 * - 排除 `ALWAYS_ALLOWED_TOOLS`（`ask_user` 常开，不需要也不该写进 allow）。
 */
export function defaultToolsAllow(options: WorkTokenOptions | null): string[] {
  const source =
    options?.tools && options.tools.length > 0
      ? options.tools
      : FALLBACK_TOOL_GROUPS.flatMap((group) => group.tools)
  return dedupe(source).filter((tool) => !ALWAYS_ALLOWED_TOOLS.includes(tool))
}

/** 两个工具列表是否是同一个集合（顺序、重复都不影响）。 */
export function isUntouchedDefault(current: string[], openingDefault: string[]): boolean {
  const left = new Set(current)
  const right = new Set(openingDefault)
  if (left.size !== right.size) return false
  for (const tool of right) {
    if (!left.has(tool)) return false
  }
  return true
}

/**
 * options 异步晚到时同步新草稿的默认工具。
 *
 * 只有「仍然是打开时的默认集合」才切到新默认（新工具补进来、部署没有的工具
 * 去掉）；用户手动勾选/取消过（包括点模板）就原样保留，绝不覆盖。
 */
export function syncDefaultTools(
  current: string[],
  openingDefault: string[],
  nextDefault: string[],
): string[] {
  if (!isUntouchedDefault(current, openingDefault)) return current
  return [...nextDefault]
}

/** 表单 → 后端 grants。空行一律丢掉，`network.hosts` 只在 allowlist 下写。 */
export function formToGrants(form: WorkTokenForm): Record<string, unknown> {
  const fs = form.fs
    .map((rule) => ({ root: rule.root.trim(), mode: rule.mode }))
    .filter((rule) => rule.root !== '')
  const repos = form.repos
    .map((repo) => ({
      remote: repo.remote.trim(),
      actions: repo.actions.length > 0 ? repo.actions : (['read'] as RepoAction[]),
      branches: dedupe(repo.branches),
      credential_secret: repo.credentialSecret.trim(),
    }))
    .filter((repo) => repo.remote !== '')
    .map((repo) => {
      // `credential_secret` 为空时不要写空串：后端 pydantic 会把空串当「没配」，
      // 但显式留空字段会让保存前后 JSON 抖动，界面上也不好解释。
      const { credential_secret, ...rest } = repo
      return credential_secret ? { ...rest, credential_secret } : rest
    })
  const grants: Record<string, unknown> = {
    ...form.extra,
    version: 1,
    tools: { allow: dedupe(form.toolsAllow), deny: dedupe(form.toolsDeny) },
    fs,
    repos,
    network:
      form.networkMode === 'allowlist'
        ? { mode: 'allowlist', hosts: dedupe(form.networkHosts) }
        : { mode: form.networkMode, hosts: [] },
    secrets: dedupe(form.secrets),
    skills: dedupe(form.skills),
  }
  return grants
}

export interface FormIssue {
  level: 'error' | 'warn'
  text: string
}

const isUnder = (path: string, roots: string[]): boolean => {
  if (path === '$workspace' || path === '$project') return true
  return roots.some((root) => path === root || path.startsWith(root.replace(/\/+$/, '') + '/'))
}

/**
 * 把 remote 归一成 `host/owner/repo`（可含 glob），与后端 `normalize_remote` 同语义。
 *
 * 只做界面分支与校验用：`git@github.com:acme/x.git`、`https://github.com/acme/x`、
 * `ssh://git@github.com/acme/x` 和裸 `github.com/acme/x` 都收敛到同一串，
 * 这样「host 是否在 allowed_repo_hosts 内」的判断才不会误报。
 */
export function normalizeRemote(remote: string): string {
  const value = remote.trim()
  if (!value) return ''
  if (/^[A-Za-z0-9.-]+\/[^/\s]+\/[^/\s]+$/.test(value) && !value.includes('://')) {
    return value.replace(/\/+$/, '').toLowerCase().replace(/\.git$/, '')
  }
  let host = ''
  let path = ''
  const scp = /^git@([^:]+):(.+)$/.exec(value)
  if (scp) {
    host = scp[1]
    path = scp[2]
  } else {
    try {
      const parsed = new URL(value)
      host = parsed.hostname
      path = parsed.pathname.replace(/^\/+/, '')
    } catch {
      return value.toLowerCase()
    }
  }
  path = path.replace(/^\/+|\/+$/g, '').replace(/\.git$/, '')
  if (!host || !path) return value.toLowerCase()
  return `${host.toLowerCase()}/${path}`
}

/** 从 remote 里取 host（沿用 `normalizeRemote` 的归一化）。 */
export function remoteHost(remote: string): string {
  const normalized = normalizeRemote(remote)
  return normalized.split('/', 1)[0]?.toLowerCase() ?? ''
}

/**
 * 凭证名是否落在部署白名单内。
 *
 * 后端 `grantable_secrets` 支持通配（`github_pat_*`）：受管部署没法预知用户会
 * 建哪一把 PAT，但能限定前缀。这里用同一套语义，避免界面说「越界」而服务端放行。
 */
export function secretAllowed(name: string, patterns: string[]): boolean {
  const target = name.trim()
  if (!target) return false
  return patterns.some((pattern) => {
    if (!pattern.includes('*')) return pattern === target
    const escaped = pattern.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*')
    return new RegExp(`^${escaped}$`).test(target)
  })
}

/**
 * 凭证是否可被令牌引用：界面登记过的 ∪ 部署白名单（含通配）。
 *
 * 与服务端 `secret_allowed()` 同义：登记过的凭证不需要运维再配前缀。
 */
export function credentialAllowed(name: string, options: WorkTokenOptions | null): boolean {
  const target = name.trim()
  if (!target || !options) return true
  if (options.credentials.some((item) => item.name === target)) return true
  return secretAllowed(target, options.grantable_secrets)
}

/** 工具清单（`GET /tools`）→ 分组；不认识的落在「其他」组。 */
export function groupTools(
  toolNames: string[],
  options: WorkTokenOptions | null,
): ToolGroup[] {
  const risky = new Set(options?.high_risk_tools ?? [])
  // 服务端没给清单（工具运行时没起来）时退回内置分组，别让编辑器空着。
  if (toolNames.length === 0) {
    return FALLBACK_TOOL_GROUPS.map((group) => ({ ...group, tools: [...group.tools] }))
  }
  const available = new Set(toolNames)
  const groups = FALLBACK_TOOL_GROUPS.map((group) => ({
    ...group,
    // 只留工具表里真的有的：某次部署可能关掉了 `bash` 或 `write`。
    tools: group.tools.filter((name) => available.has(name)),
  })).filter((group) => group.tools.length > 0)
  const known = new Set(FALLBACK_TOOL_GROUPS.flatMap((group) => group.tools))
  const rest = toolNames.filter((name) => !known.has(name) && !ALWAYS_ALLOWED_TOOLS.includes(name))
  if (rest.length > 0) groups.push({ id: 'other', label: '其他（插件与 MCP）', tools: rest })
  // 高风险标记以服务端为准：`high_risk_tools` 是运维配的，不是前端猜的。
  return groups.map((group) => ({
    ...group,
    risky: group.risky || group.tools.some((tool) => risky.has(tool)),
  }))
}

/**
 * 保存前按部署上限做一遍与后端同义的检查。
 *
 * 这里只做「能提前告诉用户」的部分（越界目录、未授权 host、白名单外凭证、
 * 空仓库/空目录、推送但没凭证）；真正的判定仍由服务端 `normalize_grants` 说了算，
 * 两边不一致时以服务端报错为准。
 */
export function validateForm(
  form: WorkTokenForm,
  options: WorkTokenOptions | null,
): FormIssue[] {
  const issues: FormIssue[] = []
  if (!form.name.trim()) issues.push({ level: 'error', text: '名称不能为空' })
  if (form.fs.length === 0) {
    issues.push({ level: 'warn', text: '没有授权任何目录，agent 无法读写文件' })
  }
  for (const rule of form.fs) {
    const root = rule.root.trim()
    if (!root) continue
    if (options && !isUnder(root, options.grantable_roots)) {
      issues.push({
        level: 'error',
        text: `目录 ${root} 不在部署方 allowed_roots 内，保存会被拒绝`,
      })
    }
    const declared = options?.roots?.find((item) => item.path === root)
    if (declared?.readonly && rule.mode === 'rw') {
      issues.push({
        level: 'error',
        text: `目录 ${root} 被部署方标记为只读，不能申请读写`,
      })
    }
  }
  const hosts = options?.allowed_repo_hosts ?? []
  for (const repo of form.repos) {
    const remote = repo.remote.trim()
    if (!remote) continue
    const host = remoteHost(remote)
    if (host && hosts.length > 0 && !hosts.includes(host)) {
      issues.push({
        level: 'error',
        text: `仓库 host ${host} 不在允许范围（${hosts.join('、')}）`,
      })
    }
    if (repo.actions.includes('push') && !repo.credentialSecret.trim()) {
      issues.push({
        level: 'warn',
        text: `仓库 ${remote} 允许推送但没有选凭证，推送时会因缺凭据失败`,
      })
    }
    if (repo.credentialSecret.trim() && options && !credentialAllowed(repo.credentialSecret, options)) {
      issues.push({
        level: 'error',
        text: `凭证 ${repo.credentialSecret} 未登记，也不在部署白名单内`,
      })
    }
  }
  for (const name of form.secrets) {
    if (options && !credentialAllowed(name, options)) {
      issues.push({ level: 'error', text: `凭证 ${name} 未登记，也不在部署白名单内` })
    }
  }
  if (form.networkMode === 'allowlist' && form.networkHosts.length === 0) {
    issues.push({ level: 'warn', text: '网络选了白名单但没有填 host，等于禁网' })
  }
  const risky = (options?.high_risk_tools ?? []).filter((tool) =>
    form.toolsAllow.includes(tool),
  )
  if (risky.length > 0) {
    issues.push({
      level: 'warn',
      // 审批模式是 auto / never 时这些工具也不会弹确认（「全放行」就是全放行），
      // 所以这里只说「能做什么」，不能承诺「照样会逐个审批」。
      text: `含高风险工具 ${risky.join('、')}：审批模式为「逐次」时每次调用都要在对话里确认，选「全放行」则不弹`,
    })
  }
  return issues
}

export function hasBlockingIssue(issues: FormIssue[]): boolean {
  return issues.some((issue) => issue.level === 'error')
}

export interface FormSummary {
  tools: number
  fs: number
  repos: number
  network: string
  secrets: number
  skills: number
}

/** 列表页的「工具 3 · 目录 1 · …」胶囊，与后端 grant_summary 同口径。 */
export function summarizeForm(form: WorkTokenForm): FormSummary {
  const secrets = new Set<string>(form.secrets)
  for (const repo of form.repos) {
    const name = repo.credentialSecret.trim()
    if (name) secrets.add(name)
  }
  return {
    tools: dedupe(form.toolsAllow).length,
    fs: form.fs.filter((rule) => rule.root.trim() !== '').length,
    repos: form.repos.filter((repo) => repo.remote.trim() !== '').length,
    network: form.networkMode,
    secrets: secrets.size,
    skills: dedupe(form.skills).length,
  }
}

/** 把任意字符串切成胶囊输入用的小列表（逗号 / 空白都算分隔）。 */
export function splitTokens(text: string): string[] {
  return dedupe(text.split(/[,，\s]+/))
}

/** 表单 → `datetime-local` 兼容的本地时间串。 */
export function toLocalInput(iso: string | null | undefined): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`
}

/** `datetime-local` → 后端要的 ISO；空串表示清掉过期时间。 */
export function fromLocalInput(value: string): string | null {
  if (!value.trim()) return null
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date.toISOString()
}

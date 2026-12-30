/**
 * 设置页的「有没有未保存修改」判定。
 *
 * 这里只做纯比较，不碰 React，方便单测。比较前统一规范化，避免下面这些
 * 假脏（没改也提示「有未保存的修改」）：
 *
 * - 厂商列表的顺序、空行：`vendorsDirty` 先丢掉没填 provider 的行，再排序比较；
 * - 数字字段：草稿里是字符串，按数值比较（`'01024'` 与 `1024` 等价），
 *   空串按 0 处理（与保存时的 `Number(value || 0)` 一致）；
 * - 目录 / 白名单这类逐行文本：忽略空行、行首尾空白与顺序；
 * - 逗号分隔的 `extra_models`：忽略空格与顺序。
 *
 * 枚举字段按保存时使用的兜底值比较（见 SettingsPage 初始化草稿的地方），
 * 这样草稿刚由快照生成时一定不脏。
 */

import type { AgentSettingsResponse } from '../../api/types'
import { fromVendorDraft, type VendorDraft } from './settingsDraft'

/** 沙箱与 agent 页的草稿（数字字段在界面上是字符串）。 */
export interface AgentDraft {
  rootsText: string
  defaultWorkspace: string
  worktreesRoot: string
  gitMirror: string
  maxTurnTokens: string
  maxTurnCost: string
  maxTurnRounds: string
  detachedTurnTokens: string
  detachedTurnCost: string
  allowBash: boolean
  bashSandbox: 'auto' | 'bwrap' | 'none'
  sandboxNetwork: boolean
  skillsText: string
  graphPathsText: string
  approvalMode: 'manual' | 'auto' | 'partition' | 'always'
  autoResume: 'off' | 'ask' | 'resume'
  autoResumeUnsettled: 'off' | 'ask' | 'resume'
  autoResumeSettleMs: string
  autoResumeConcurrency: string
  autoResumeSelectionLimit: string
  autoApproveText: string
  allowProjectRelax: boolean
  /** `subagent` 工具的默认模型；留空 = 跟随模型路由默认。 */
  subagentModel: string
  /** 产出卡片收的后缀，界面上是逐行文本（`.md` / `md` 都认）。 */
  extensionsText: string
}

/**
 * 厂商草稿 → 可比较的键；没填 provider 的行返回 null（保存时也会被丢掉）。
 * `extra_models` 的顺序不算修改：模型列表重排不改变配置语义。
 */
function vendorKey(draft: VendorDraft): string | null {
  const vendor = fromVendorDraft(draft)
  if (!vendor.provider) return null
  return JSON.stringify({ ...vendor, extra_models: [...vendor.extra_models].sort() })
}

function normalizeVendorList(drafts: readonly VendorDraft[] | null | undefined): string[] {
  return (drafts ?? [])
    .map(vendorKey)
    .filter((key): key is string => key !== null)
    .sort()
}

/** 厂商草稿与快照是否有语义差异（忽略顺序、空行与字段空白）。 */
export function vendorsDirty(
  current: readonly VendorDraft[] | null | undefined,
  snapshot: readonly VendorDraft[] | null | undefined,
): boolean {
  if (current == null) return false // 草稿还没从快照生成，谈不上修改
  const left = normalizeVendorList(current)
  const right = normalizeVendorList(snapshot)
  return left.length !== right.length || left.some((key, index) => key !== right[index])
}

/** 打开中的服务商编辑器是否处于「未保存」状态。 */
export function providerDraftDirty(
  draft: VendorDraft | null | undefined,
  saved: VendorDraft | null | undefined,
  /** 新填了密钥或勾了删除密钥（这两项不在 VendorDraft 里）。 */
  secretEdited = false,
): boolean {
  if (!draft) return false
  if (secretEdited) return true
  // 新增服务商没有「已保存版本」：编辑器一打开就是未保存状态。
  if (!saved) return true
  return vendorKey(draft) !== vendorKey(saved)
}

/** 数字输入 → 数值；空串按 0（与保存时的 `Number(value || 0)` 一致）。 */
function normalizeDraftNumber(text: string): number {
  const trimmed = text.trim()
  if (!trimmed) return 0
  return Number(trimmed)
}

function sameNumber(
  text: string,
  saved: number | null | undefined,
  fallback: number,
): boolean {
  const expected = saved ?? fallback
  const actual = normalizeDraftNumber(text)
  if (Number.isNaN(actual) && Number.isNaN(expected)) return true
  return actual === expected
}

function sameText(text: string, saved: string | null | undefined): boolean {
  return text.trim() === (saved ?? '').trim()
}

/** 逐行文本 → 去空行、去首尾空白、排序后的列表。 */
function normalizeLines(text: string): string[] {
  return text
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
    .sort()
}

function sameLines(text: string, saved: readonly string[] | null | undefined): boolean {
  const left = normalizeLines(text)
  const right = (saved ?? [])
    .map((line) => line.trim())
    .filter(Boolean)
    .sort()
  return left.length === right.length && left.every((line, index) => line === right[index])
}

/**
 * 后缀逐行文本 → 规范化后的集合。
 *
 * 与保存时的规则一致（去空白 → 补前导点 → 小写），并且忽略顺序与重复：
 * `.md` 写成 `MD`、调换两行都不算修改。
 */
function normalizeExtensionsText(text: string): string[] {
  const cleaned = text
    .split('\n')
    .map((line) => line.trim().toLowerCase())
    .filter(Boolean)
    .map((line) => (line.startsWith('.') ? line : `.${line}`))
  return [...new Set(cleaned)].sort()
}

function sameExtensions(text: string, saved: readonly string[] | null | undefined): boolean {
  const left = normalizeExtensionsText(text)
  const right = [...new Set((saved ?? []).map((item) => item.trim().toLowerCase()).filter(Boolean))]
    .map((item) => (item.startsWith('.') ? item : `.${item}`))
    .sort()
  return left.length === right.length && left.every((item, index) => item === right[index])
}

function sameBool(value: boolean, saved: boolean | null | undefined, fallback = false): boolean {
  return Boolean(value) === Boolean(saved ?? fallback)
}

/**
 * agent 草稿与已保存配置是否有差异。
 *
 * 只比较草稿里出现的字段；`dangling_nudge_limit` 等界面不展示的字段保存时
 * 由 `...base` 原样带回，不参与脏检测。
 */
export function agentDraftDirty(
  draft: AgentDraft | null | undefined,
  saved: AgentSettingsResponse | null | undefined,
): boolean {
  if (!draft || !saved) return false
  return (
    !sameLines(draft.rootsText, saved.allowed_roots) ||
    !sameText(draft.defaultWorkspace, saved.default_workspace) ||
    !sameText(draft.worktreesRoot, saved.worktrees_root) ||
    !sameText(draft.gitMirror, saved.git_mirror) ||
    !sameNumber(draft.maxTurnTokens, saved.max_turn_input_tokens, 0) ||
    !sameNumber(draft.maxTurnCost, saved.max_turn_cost, 0) ||
    !sameNumber(draft.maxTurnRounds, saved.max_turn_rounds, 0) ||
    !sameNumber(draft.detachedTurnTokens, saved.detached_max_turn_input_tokens, 0) ||
    !sameNumber(draft.detachedTurnCost, saved.detached_max_turn_cost, 0) ||
    !sameBool(draft.allowBash, saved.allow_bash_sandbox) ||
    draft.bashSandbox !== (saved.bash_sandbox ?? 'auto') ||
    !sameBool(draft.sandboxNetwork, saved.sandbox_network, true) ||
    !sameLines(draft.skillsText, saved.skills_dirs) ||
    !sameLines(draft.graphPathsText, saved.graph_paths) ||
    draft.approvalMode !== (saved.approval_mode ?? 'manual') ||
    draft.autoResume !== (saved.auto_resume ?? 'ask') ||
    draft.autoResumeUnsettled !== (saved.auto_resume_unsettled ?? 'ask') ||
    !sameNumber(draft.autoResumeSettleMs, saved.auto_resume_settle_ms, 60000) ||
    !sameNumber(draft.autoResumeConcurrency, saved.auto_resume_concurrency, 2) ||
    !sameNumber(draft.autoResumeSelectionLimit, saved.auto_resume_selection_limit, 10) ||
    !sameLines(draft.autoApproveText, saved.auto_approve) ||
    !sameBool(draft.allowProjectRelax, saved.allow_project_relax) ||
    !sameText(draft.subagentModel, saved.subagent_model) ||
    !sameExtensions(draft.extensionsText, saved.deliverable_extensions)
  )
}

/** 设置页整体是否脏：任一部分有未保存修改即为脏。 */
export function isDirty(parts: {
  vendorsDirty: boolean
  agentDirty: boolean
  providerDirty: boolean
  /** 子组件草稿：Web 搜索 / MCP / 工作令牌 / 价目表。 */
  searchDirty?: boolean
  mcpDirty?: boolean
  tokensDirty?: boolean
  pricingDirty?: boolean
}): boolean {
  return (
    parts.vendorsDirty ||
    parts.agentDirty ||
    parts.providerDirty ||
    parts.searchDirty === true ||
    parts.mcpDirty === true ||
    parts.tokensDirty === true ||
    parts.pricingDirty === true
  )
}

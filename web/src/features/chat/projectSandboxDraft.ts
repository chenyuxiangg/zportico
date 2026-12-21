import type { ProjectSandboxOverrides, ProjectSandboxPolicy } from '../../api/types'

export type SandboxMode = 'auto' | 'bwrap' | 'none'
export type ApprovalMode = 'manual' | 'auto' | 'partition' | 'always'

/** 沙箱模式从严到宽的次序：项目只能往「更严」的方向选。 */
export const SANDBOX_RANK: Record<SandboxMode, number> = { bwrap: 2, auto: 1, none: 0 }
export const APPROVAL_RANK: Record<ApprovalMode, number> = {
  always: 3,
  manual: 2,
  partition: 1,
  auto: 0,
}

/** 一项覆盖的三态：继承全局 / 已单独设置。 */
export type Draft = {
  sandbox: SandboxMode | ''
  network: boolean | null
  approval: ApprovalMode | ''
  autoApprove: string
  secretMasks: string
  extraReadRoots: string
  extraWriteRoots: string
}

export const lines = (value: string): string[] =>
  value
    .split('\n')
    .map((item) => item.trim())
    .filter(Boolean)

export function draftFrom(policy: ProjectSandboxPolicy): Draft {
  const o = policy.overrides ?? {}
  return {
    sandbox: (o.bash_sandbox ?? '') as Draft['sandbox'],
    network: typeof o.sandbox_network === 'boolean' ? o.sandbox_network : null,
    approval: (o.approval_mode ?? '') as Draft['approval'],
    autoApprove: (o.auto_approve ?? []).join('\n'),
    secretMasks: (o.secret_masks ?? []).join('\n'),
    extraReadRoots: (o.extra_read_roots ?? []).join('\n'),
    extraWriteRoots: (o.extra_write_roots ?? []).join('\n'),
  }
}

export function toPayload(draft: Draft): ProjectSandboxOverrides {
  const payload: ProjectSandboxOverrides = {}
  if (draft.sandbox) payload.bash_sandbox = draft.sandbox
  if (draft.network !== null) payload.sandbox_network = draft.network
  if (draft.approval) payload.approval_mode = draft.approval
  // 只有真的写过白名单才提交，否则「空列表」会被当成「收窄到空」。
  const approve = lines(draft.autoApprove)
  if (approve.length > 0) payload.auto_approve = approve
  const masks = lines(draft.secretMasks)
  if (masks.length > 0) payload.secret_masks = masks
  const extraRead = lines(draft.extraReadRoots)
  if (extraRead.length > 0) payload.extra_read_roots = extraRead
  const extraWrite = lines(draft.extraWriteRoots)
  if (extraWrite.length > 0) payload.extra_write_roots = extraWrite
  return payload
}


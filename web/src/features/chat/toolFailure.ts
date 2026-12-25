import type { ToolFailure } from '../../api/types'

/**
 * 工具失败的结构化错误（判据 11）。
 *
 * 服务端给 `{ name, code, reason? }`；界面按 `code` 判别失败原因，
 * 不再解析错误文本（错误文本会变，码不会）。
 */

/** 结构化错误码 → 中文。DSH 对齐的那几个在最上面，Portico 扩展的在后面。 */
const ERROR_CODE_LABEL: Record<string, string> = {
  APPROVAL_REJECTED: '审批被拒绝',
  APPROVAL_CANCELLED: '审批已取消',
  APPROVAL_UNAVAILABLE: '审批不可用',
  HUMAN_INPUT_CANCELLED: '提问已取消',
  ABORTED: '执行中断',
  ABORTED_BEFORE_DISPATCH: '未派发即中止',
  TOOL_TIMEOUT: '执行超时',
  UNKNOWN_TOOL: '工具未注册',
  TOOL_CONTEXT_UNAVAILABLE: '工具不可用',
  INVALID_ARGUMENTS: '参数不合法',
  TOOL_FAILED: '执行失败',
  PERMISSION_DENIED: '缺少授权',
}

/** 码 → 中文；没登记的码原样返回（宁可显示原码，也不要猜）。 */
export function toolFailureLabel(code?: string | null): string | null {
  if (!code) return null
  return ERROR_CODE_LABEL[code] ?? code
}

/** 从条目 meta 的 `vendor` 里读结构化错误；没有就返回 null。 */
export function readToolFailure(vendor: unknown): ToolFailure | null {
  if (!vendor || typeof vendor !== 'object') return null
  const error = (vendor as Record<string, unknown>).error
  if (!error || typeof error !== 'object') return null
  const record = error as Record<string, unknown>
  const code = typeof record.code === 'string' ? record.code : ''
  if (!code) return null
  const name = typeof record.name === 'string' ? record.name : ''
  const reason = typeof record.reason === 'string' ? record.reason : undefined
  return reason === undefined ? { name, code } : { name, code, reason }
}

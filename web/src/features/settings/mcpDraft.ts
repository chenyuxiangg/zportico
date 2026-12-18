/**
 * MCP 设置页的草稿转换。
 *
 * 表单把 `args` 当成逐行文本、`env` 当成 `KEY=value` 逐行文本来编辑，提交前转回结构化数据。
 * 关键约束：界面**不展示**的字段（`url`、`tool_prompts`）必须原样带回去。
 * 注册表允许手写，这些字段里可能是人手填的内容——把它们写成空值，会让「只改了超时」
 * 这样的一次保存把别人的配置静默抹掉。
 */

import type {
  McpServerInfo,
  McpServerPayload,
  McpToolInfo,
  McpTransport,
} from '../../api/types'

/** 界面里的 MCP server 草稿。 */
export interface McpDraft {
  /** 正在编辑的 server 名；null = 新增。名字就是工具前缀，改了等于换一个 server。 */
  original: string | null
  name: string
  command: string
  argsText: string
  envText: string
  timeout: string
  tools: McpToolInfo[]
  /** 本地 stdio server 的 URL 不展示，原样回传（手写注册表里可能有）。 */
  url: string
  /** 界面不展示，原样回传。 */
  toolPrompts: Record<string, string>
  transport: McpTransport
  /** `KEY: value` 逐行文本；值可能是 `***` 占位符。 */
  headersText: string
}

export const EMPTY_DRAFT: McpDraft = {
  original: null,
  name: '',
  command: '',
  argsText: '',
  envText: '',
  timeout: '30000',
  tools: [],
  url: '',
  toolPrompts: {},
  transport: 'auto',
  headersText: '',
}

/** 注册表里的 server → 草稿。 */
export function toDraft(server: McpServerInfo): McpDraft {
  return {
    original: server.name,
    name: server.name,
    command: server.command,
    argsText: server.args.join('\n'),
    // 回显的是 *** 占位符：原样提交就等于「不改密钥」。
    envText: Object.entries(server.env)
      .map(([key, value]) => `${key}=${value}`)
      .join('\n'),
    timeout: String(server.timeout_ms),
    tools: server.tools,
    url: server.url,
    toolPrompts: server.tool_prompts,
    transport: server.transport,
    headersText: Object.entries(server.headers)
      .map(([key, value]) => `${key}: ${value}`)
      .join('\n'),
  }
}

/** 把 `KEY: value` 的文本行解析成对象（HTTP 头用冒号，与 env 的等号区分）。 */
export function parseHeaders(text: string): Record<string, string> {
  const out: Record<string, string> = {}
  for (const raw of text.split('\n')) {
    const line = raw.trim()
    if (!line || line.startsWith('#')) continue
    const index = line.indexOf(':')
    if (index <= 0) continue
    out[line.slice(0, index).trim()] = line.slice(index + 1).trim()
  }
  return out
}

/** 把 `KEY=value` 的文本行解析成对象；忽略空行与注释行。 */
export function parseEnv(text: string): Record<string, string> {
  const out: Record<string, string> = {}
  for (const raw of text.split('\n')) {
    const line = raw.trim()
    if (!line || line.startsWith('#')) continue
    const index = line.indexOf('=')
    if (index <= 0) continue
    out[line.slice(0, index).trim()] = line.slice(index + 1).trim()
  }
  return out
}

/** 草稿 → 写入体。超时非正数时退回 30s（后端会再校验一次）。 */
export function toPayload(draft: McpDraft): McpServerPayload {
  const timeout = Number(draft.timeout)
  return {
    command: draft.command.trim(),
    args: draft.argsText
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean),
    env: parseEnv(draft.envText),
    url: draft.url,
    transport: draft.transport,
    headers: parseHeaders(draft.headersText),
    timeout_ms: Number.isFinite(timeout) && timeout > 0 ? Math.round(timeout) : 30000,
    tools: draft.tools,
    tool_prompts: draft.toolPrompts,
  }
}

/** 把重载结果翻成一句人话（生效失败要说出来，不能假装成功）。 */
export function describeApplied(applied: { reloaded: string[]; skipped: string[] }): string {
  const parts: string[] = []
  if (applied.reloaded.length > 0) parts.push(`已重载 ${applied.reloaded.join('、')}`)
  if (applied.skipped.length > 0) parts.push(`未生效：${applied.skipped.join('；')}`)
  return parts.length > 0 ? parts.join('；') : '已写入注册表'
}

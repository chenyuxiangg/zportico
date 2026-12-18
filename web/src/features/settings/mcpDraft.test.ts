import { describe, expect, it } from 'vitest'

import type { McpServerInfo } from '../../api/types'
import { EMPTY_DRAFT, describeApplied, parseEnv, toDraft, toPayload } from './mcpDraft'

const SERVER: McpServerInfo = {
  name: 'jira',
  command: 'npx',
  args: ['-y', '@modelcontextprotocol/server-everything'],
  // 列表接口只会给占位符，不会是明文
  env: { TOKEN: '***' },
  url: 'http://127.0.0.1:7777/sse',
  timeout_ms: 15000,
  tools: [{ name: 'search', description: '搜索', parameters: { type: 'object' }, prompt: '先查项目' }],
  tool_prompts: { search: '先查项目' },
}

describe('parseEnv', () => {
  it('解析 KEY=value，忽略空行与注释', () => {
    expect(parseEnv('A=1\n\n# 注释\nB = two = 2 \nbroken\n=no-key')).toEqual({
      A: '1',
      B: 'two = 2',
    })
  })

  it('空文本得到空对象', () => {
    expect(parseEnv('   \n')).toEqual({})
  })
})

describe('MCP 草稿', () => {
  it('注册表 → 草稿：参数与 env 逐行展示', () => {
    const draft = toDraft(SERVER)
    expect(draft.original).toBe('jira')
    expect(draft.argsText).toBe('-y\n@modelcontextprotocol/server-everything')
    // 密钥只回显占位符，界面拿不到明文
    expect(draft.envText).toBe('TOKEN=***')
    expect(draft.timeout).toBe('15000')
  })

  it('往返不改内容', () => {
    expect(toPayload(toDraft(SERVER))).toEqual({
      command: 'npx',
      args: ['-y', '@modelcontextprotocol/server-everything'],
      env: { TOKEN: '***' },
      url: 'http://127.0.0.1:7777/sse',
      timeout_ms: 15000,
      tools: SERVER.tools,
      tool_prompts: { search: '先查项目' },
    })
  })

  it('界面不展示的 url 与 tool_prompts 不能丢', () => {
    // 只改超时：手写在注册表里的 url / 工具提示词必须原样带回去
    const payload = toPayload({ ...toDraft(SERVER), timeout: '60000' })
    expect(payload.url).toBe('http://127.0.0.1:7777/sse')
    expect(payload.tool_prompts).toEqual({ search: '先查项目' })
    expect(payload.timeout_ms).toBe(60000)
  })

  it('参数按行切分并丢掉空行', () => {
    const payload = toPayload({ ...EMPTY_DRAFT, name: 'x', command: ' run ', argsText: ' a \n\n b\n' })
    expect(payload.command).toBe('run')
    expect(payload.args).toEqual(['a', 'b'])
  })

  it('超时非法时退回 30s', () => {
    expect(toPayload({ ...EMPTY_DRAFT, timeout: 'abc' }).timeout_ms).toBe(30000)
    expect(toPayload({ ...EMPTY_DRAFT, timeout: '0' }).timeout_ms).toBe(30000)
    expect(toPayload({ ...EMPTY_DRAFT, timeout: '-5' }).timeout_ms).toBe(30000)
    expect(toPayload({ ...EMPTY_DRAFT, timeout: '1500.6' }).timeout_ms).toBe(1501)
  })
})

describe('describeApplied', () => {
  it('重载成功只报重载', () => {
    expect(describeApplied({ reloaded: ['mcp.runtime'], skipped: [] })).toBe('已重载 mcp.runtime')
  })

  it('生效失败要说出来', () => {
    expect(describeApplied({ reloaded: [], skipped: ['mcp.runtime：boom'] })).toContain('未生效')
  })

  it('都没有时说明已写盘', () => {
    expect(describeApplied({ reloaded: [], skipped: [] })).toBe('已写入注册表')
  })
})

import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '../../api/client'
import type { McpServerInfo, McpServerPayload, McpToolInfo } from '../../api/types'
import { Button } from '../../components/Button'

const INPUT =
  'h-8 w-full rounded-md border border-line-strong bg-surface px-2 text-13 text-ink placeholder:text-ink-3 focus:outline-none'

interface Props {
  busy: boolean
  run: (action: () => Promise<string>) => void
}

/** 把重载结果翻成一句人话（生效失败要说出来，不能假装成功）。 */
function describeApplied(applied: { reloaded: string[]; skipped: string[] }): string {
  const parts: string[] = []
  if (applied.reloaded.length > 0) parts.push(`已重载 ${applied.reloaded.join('、')}`)
  if (applied.skipped.length > 0) parts.push(`未生效：${applied.skipped.join('；')}`)
  return parts.length > 0 ? parts.join('；') : '已写入注册表'
}

interface Draft {
  /** 正在编辑的 server 名；null = 新增。名字就是工具前缀，改了等于换一个 server。 */
  original: string | null
  name: string
  command: string
  argsText: string
  envText: string
  timeout: string
  tools: McpToolInfo[]
}

const EMPTY: Draft = {
  original: null,
  name: '',
  command: '',
  argsText: '',
  envText: '',
  timeout: '30000',
  tools: [],
}

function toDraft(server: McpServerInfo): Draft {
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
  }
}

/** 把 `KEY=value` 的文本行解析成对象；忽略空行与注释。 */
function parseEnv(text: string): Record<string, string> {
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

function toPayload(draft: Draft): McpServerPayload {
  const timeout = Number(draft.timeout)
  return {
    command: draft.command.trim(),
    args: draft.argsText
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean),
    env: parseEnv(draft.envText),
    url: '',
    timeout_ms: Number.isFinite(timeout) && timeout > 0 ? Math.round(timeout) : 30000,
    tools: draft.tools,
    tool_prompts: {},
  }
}

/**
 * 设置页「MCP」：维护 `mcp_servers.json`。
 *
 * 这里只做两件事——写注册表、拉 `tools/list`。工具清单是模型能看到的 schema，
 * 手工抄容易错，所以「拉取工具」把 server 自己声明的 schema 直接写回注册表。
 */
export function McpSettings({ busy, run }: Props) {
  const queryClient = useQueryClient()
  const state = useQuery({ queryKey: ['settings', 'mcp'], queryFn: api.listMcpServers })
  const [draft, setDraft] = useState<Draft | null>(null)
  const [openTool, setOpenTool] = useState<string | null>(null)

  const refresh = async () => {
    setDraft(null)
    setOpenTool(null)
    await queryClient.invalidateQueries({ queryKey: ['settings', 'mcp'] })
    await queryClient.invalidateQueries({ queryKey: ['tools'] })
  }

  if (state.isError) {
    return <p className="text-13 text-bad">读取 MCP 配置失败：{state.error.message}</p>
  }
  if (!state.data) return <p className="text-13 text-ink-3">读取中…</p>
  if (!state.data.available) {
    return <p className="text-13 text-ink-3">mcp.runtime 插件未启用，MCP 配置不可用。</p>
  }

  const servers = state.data.items
  const editing = draft !== null

  const save = () => {
    if (!draft) return
    const name = draft.name.trim()
    run(async () => {
      const result = await api.saveMcpServer(name, toPayload(draft))
      // 改名等于新建一个 server + 删掉旧的：工具前缀跟着名字走。
      if (draft.original && draft.original !== name) {
        await api.deleteMcpServer(draft.original)
      }
      await refresh()
      return `${name} 已保存；${describeApplied(result.applied)}`
    })
  }

  return (
    <section className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-2 border-b border-line pb-2">
        <h2 className="text-15 font-semibold text-ink">MCP server</h2>
        <span className="min-w-0 truncate text-[11px] text-ink-3" title={state.data.registry_path}>
          {state.data.registry_path || '未配置注册表路径'}
        </span>
        <div className="ml-auto flex items-center gap-2">
          <span className="text-[11px] text-ink-3 tnum">
            {servers.length} 个 server · {state.data.tool_count} 个工具已注册
          </span>
          <Button
            size="sm"
            disabled={busy}
            onClick={() => setDraft(editing ? null : { ...EMPTY })}
          >
            {editing ? '取消' : '新增 server'}
          </Button>
        </div>
      </div>

      <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
        {servers.map((server) => (
          <div key={server.name} className="border-b border-line last:border-b-0">
            <div className="flex flex-wrap items-center gap-2 px-3 py-2">
              <span className="font-mono text-13 text-ink">{server.name}</span>
              <span className="min-w-0 truncate text-[11px] text-ink-3" title={server.args.join(' ')}>
                {server.command} {server.args.join(' ')}
              </span>
              <span className="ml-auto flex items-center gap-1">
                <span className="text-[11px] text-ink-3 tnum">{server.tools.length} 个工具</span>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={busy}
                  onClick={() =>
                    run(async () => {
                      const result = await api.discoverMcpTools(server.name)
                      await refresh()
                      return `${server.name}：发现 ${result.tools.length} 个工具${
                        result.saved ? '，已写回注册表' : ''
                      }`
                    })
                  }
                >
                  拉取工具
                </Button>
                <Button size="sm" variant="ghost" disabled={busy} onClick={() => setDraft(toDraft(server))}>
                  编辑
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={busy}
                  aria-label={`删除 MCP server ${server.name}`}
                  onClick={() =>
                    run(async () => {
                      await api.deleteMcpServer(server.name)
                      await refresh()
                      return `${server.name} 已删除`
                    })
                  }
                >
                  删除
                </Button>
              </span>
            </div>
            {server.tools.length > 0 ? (
              <div className="flex flex-wrap gap-1 px-3 pb-2">
                {server.tools.map((tool) => (
                  <span
                    key={tool.name}
                    className="rounded-full border border-line px-2 py-0.5 font-mono text-[11px] text-ink-2"
                    title={tool.description || tool.name}
                  >
                    {tool.name}
                  </span>
                ))}
              </div>
            ) : (
              <p className="px-3 pb-2 text-[11px] text-warn">
                还没有声明的工具：点「拉取工具」自动读 server 的 tools/list。
              </p>
            )}
          </div>
        ))}
        {servers.length === 0 ? (
          <p className="px-3 py-2 text-13 text-ink-3">
            还没有 MCP server。点「新增 server」填 stdio 启动命令；保存后工具以
            <span className="font-mono"> mcp__&lt;server&gt;__&lt;tool&gt; </span>
            出现在工具表里。
          </p>
        ) : null}
      </div>

      {draft ? (
        <div className="flex flex-col gap-3 rounded-[var(--radius-card)] border border-line bg-surface px-3 py-3">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label className="flex flex-col gap-1 text-[11px] text-ink-3">
              server 名（工具前缀，小写/-/_）
              <input
                value={draft.name}
                onChange={(event) => setDraft({ ...draft, name: event.target.value })}
                placeholder="jira"
                className={`${INPUT} font-mono`}
                autoComplete="off"
              />
            </label>
            <label className="flex flex-col gap-1 text-[11px] text-ink-3">
              启动命令（stdio，只支持 command）
              <input
                value={draft.command}
                onChange={(event) => setDraft({ ...draft, command: event.target.value })}
                placeholder="npx"
                className={`${INPUT} font-mono`}
                autoComplete="off"
              />
            </label>
            <label className="flex flex-col gap-1 text-[11px] text-ink-3">
              参数（每行一个）
              <textarea
                value={draft.argsText}
                onChange={(event) => setDraft({ ...draft, argsText: event.target.value })}
                placeholder={'-y\n@modelcontextprotocol/server-everything'}
                rows={3}
                className={`${INPUT} h-auto py-1 font-mono`}
              />
            </label>
            <label className="flex flex-col gap-1 text-[11px] text-ink-3">
              环境变量（KEY=value，每行一个；已保存的值显示为 ***）
              <textarea
                value={draft.envText}
                onChange={(event) => setDraft({ ...draft, envText: event.target.value })}
                placeholder={'GITHUB_TOKEN=***'}
                rows={3}
                className={`${INPUT} h-auto py-1 font-mono`}
              />
            </label>
          </div>
          <label className="flex w-full flex-col gap-1 text-[11px] text-ink-3 sm:w-40">
            单次调用超时（毫秒）
            <input
              value={draft.timeout}
              onChange={(event) => setDraft({ ...draft, timeout: event.target.value })}
              inputMode="numeric"
              className={INPUT}
            />
          </label>

          {draft.tools.length > 0 ? (
            <div className="overflow-hidden rounded-[var(--radius-control)] border border-line">
              {draft.tools.map((tool) => (
                <div key={tool.name} className="border-b border-line last:border-b-0">
                  <button
                    type="button"
                    onClick={() => setOpenTool(openTool === tool.name ? null : tool.name)}
                    className="flex w-full items-center gap-2 px-2 py-1.5 text-left hover:bg-surface-2"
                  >
                    <span className="font-mono text-13 text-ink">{tool.name}</span>
                    <span className="min-w-0 flex-1 truncate text-[11px] text-ink-3">
                      {tool.description}
                    </span>
                    <span className="shrink-0 text-[11px] text-ink-3">
                      {openTool === tool.name ? '收起' : 'schema'}
                    </span>
                  </button>
                  {openTool === tool.name ? (
                    <pre className="max-h-56 overflow-auto border-t border-line bg-surface-2 px-2 py-1.5 font-mono text-[11px] text-ink-2">
                      {JSON.stringify(tool.parameters, null, 2)}
                    </pre>
                  ) : null}
                </div>
              ))}
            </div>
          ) : null}

          <div className="flex flex-wrap items-center gap-2">
            <Button variant="primary" size="sm" disabled={busy || !draft.name.trim()} onClick={save}>
              保存并重载 mcp.runtime
            </Button>
            <span className="text-[11px] text-ink-3">
              工具清单留空时，先保存再点「拉取工具」自动填充。
            </span>
          </div>
        </div>
      ) : null}
    </section>
  )
}

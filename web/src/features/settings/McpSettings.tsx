import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '../../api/client'
import { Button } from '../../components/Button'
import {
  EMPTY_DRAFT,
  describeApplied,
  toDraft,
  toPayload,
  type McpDraft,
} from './mcpDraft'
import type { McpTransport } from '../../api/types'

const INPUT =
  'h-8 w-full rounded-md border border-line-strong bg-surface px-2 text-13 text-ink placeholder:text-ink-3 focus:outline-none'

interface Props {
  busy: boolean
  run: (action: () => Promise<string>) => void
  /** 编辑中的 server 草稿：关闭设置页前要提醒。 */
  onDirtyChange?: (dirty: boolean) => void
}

/**
 * 设置页「MCP」：维护 `mcp_servers.json`。
 *
 * 这里只做两件事——写注册表、拉 `tools/list`。工具清单是模型能看到的 schema，
 * 手工抄容易错，所以「拉取工具」把 server 自己声明的 schema 直接写回注册表。
 */
export function McpSettings({ busy, run, onDirtyChange }: Props) {
  const queryClient = useQueryClient()
  const state = useQuery({ queryKey: ['settings', 'mcp'], queryFn: api.listMcpServers })
  const [draft, setDraft] = useState<McpDraft | null>(null)
  /**
   * 是否按「远程 server」渲染表单。auto 时看 url 有没有填：刚从 stdio server
   * 复制过来编辑、却还没填 url 的情况下也仍然显示 command 字段，不会一开卡片就空。
   */
  const isRemote = draft
    ? draft.transport === 'http' ||
      draft.transport === 'sse' ||
      (draft.transport === 'auto' && !draft.command.trim() && draft.url.trim() !== '')
    : false
  const [openTool, setOpenTool] = useState<string | null>(null)

  useEffect(() => {
    onDirtyChange?.(draft !== null)
  }, [draft, onDirtyChange])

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
        <span className="min-w-0 truncate text-12 text-ink-3" title={state.data.registry_path}>
          {state.data.registry_path || '未配置注册表路径'}
        </span>
        <div className="ml-auto flex items-center gap-2">
          <span className="text-12 text-ink-3 tnum">
            {servers.length} 个 server · {state.data.tool_count} 个工具已注册
          </span>
          <Button
            size="sm"
            disabled={busy}
            onClick={() => setDraft(editing ? null : { ...EMPTY_DRAFT })}
          >
            {editing ? '取消' : '新增 server'}
          </Button>
        </div>
      </div>

      <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
        {servers.map((server) => {
          const remote = server.transport === 'http' || server.transport === 'sse'
          return (
          <div key={server.name} className="border-b border-line last:border-b-0">
            <div className="flex flex-wrap items-center gap-2 px-3 py-2">
              <span className="font-mono text-13 text-ink">{server.name}</span>
              <span
                className="min-w-0 truncate text-12 text-ink-3"
                title={remote ? server.url : [server.command, ...server.args].join(' ')}
              >
                {/* 远程 server 没有 command，展示 URL 才看得出连的是哪儿 */}
                {remote
                  ? `${server.transport === 'sse' ? 'SSE' : 'HTTP'} ${server.url}`
                  : `${server.command} ${server.args.join(' ')}`}
              </span>
              <span className="ml-auto flex items-center gap-1">
                <span className="text-12 text-ink-3 tnum">{server.tools.length} 个工具</span>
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
                    className="rounded-full border border-line px-2 py-0.5 font-mono text-12 text-ink-2"
                    title={tool.description || tool.name}
                  >
                    {tool.name}
                  </span>
                ))}
              </div>
            ) : (
              <p className="px-3 pb-2 text-12 text-warn">
                还没有声明的工具：点「拉取工具」自动读 server 的 tools/list。
              </p>
            )}
          </div>
          )
        })}
        {servers.length === 0 ? (
          <p className="px-3 py-2 text-13 text-ink-3">
            还没有 MCP server。点「新增 server」填启动命令或远程 URL；保存后工具以
            <span className="font-mono"> mcp__&lt;server&gt;__&lt;tool&gt; </span>
            出现在工具表里。
          </p>
        ) : null}
      </div>

      {draft ? (
        <div className="flex flex-col gap-3 rounded-[var(--radius-card)] border border-line bg-surface px-3 py-3">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label className="flex flex-col gap-1 text-12 text-ink-3">
              server 名（工具前缀，小写/-/_）
              <input
                value={draft.name}
                onChange={(event) => setDraft({ ...draft, name: event.target.value })}
                placeholder="jira"
                className={`${INPUT} font-mono`}
                autoComplete="off"
              />
            </label>
            <label className="flex flex-col gap-1 text-12 text-ink-3">
              传输方式
              <select
                value={draft.transport}
                onChange={(event) =>
                  setDraft({ ...draft, transport: event.target.value as McpTransport })
                }
                className={INPUT}
              >
                <option value="auto">自动（有 command 走 stdio，否则看 url）</option>
                <option value="stdio">stdio（本地子进程）</option>
                <option value="http">Streamable HTTP（一条 URL 收发）</option>
                <option value="sse">旧式 HTTP+SSE（GET 流 + POST）</option>
              </select>
            </label>
          </div>

          {isRemote ? (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <label className="flex flex-col gap-1 text-12 text-ink-3">
                server URL
                <input
                  value={draft.url}
                  onChange={(event) => setDraft({ ...draft, url: event.target.value })}
                  placeholder="https://example.com/mcp"
                  className={`${INPUT} font-mono`}
                  autoComplete="off"
                />
              </label>
              <label className="flex flex-col gap-1 text-12 text-ink-3">
                请求头（KEY: value，每行一个；已保存的值显示为 ***）
                <textarea
                  value={draft.headersText}
                  onChange={(event) => setDraft({ ...draft, headersText: event.target.value })}
                  placeholder={'Authorization: Bearer ***'}
                  rows={3}
                  className={`${INPUT} h-auto py-1 font-mono`}
                />
              </label>
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <label className="flex flex-col gap-1 text-12 text-ink-3">
                启动命令
                <input
                  value={draft.command}
                  onChange={(event) => setDraft({ ...draft, command: event.target.value })}
                  placeholder="npx"
                  className={`${INPUT} font-mono`}
                  autoComplete="off"
                />
              </label>
              <label className="flex flex-col gap-1 text-12 text-ink-3">
                参数（每行一个）
                <textarea
                  value={draft.argsText}
                  onChange={(event) => setDraft({ ...draft, argsText: event.target.value })}
                  placeholder={'-y\n@modelcontextprotocol/server-everything'}
                  rows={3}
                  className={`${INPUT} h-auto py-1 font-mono`}
                />
              </label>
              <label className="flex flex-col gap-1 text-12 text-ink-3 sm:col-span-2">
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
          )}
          <label className="flex w-full flex-col gap-1 text-12 text-ink-3 sm:w-40">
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
                    <span className="min-w-0 flex-1 truncate text-12 text-ink-3">
                      {tool.description}
                    </span>
                    <span className="shrink-0 text-12 text-ink-3">
                      {openTool === tool.name ? '收起' : 'schema'}
                    </span>
                  </button>
                  {openTool === tool.name ? (
                    <pre className="max-h-56 overflow-auto border-t border-line bg-surface-2 px-2 py-1.5 font-mono text-12 text-ink-2">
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
            <span className="text-12 text-ink-3">
              工具清单留空时，先保存再点「拉取工具」自动填充。
            </span>
          </div>
        </div>
      ) : null}
    </section>
  )
}

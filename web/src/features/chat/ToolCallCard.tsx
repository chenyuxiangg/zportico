import type { ToolCallState } from './streamReducer'

interface ToolCallCardProps {
  tool: ToolCallState
}

/** 工具调用卡片：参数、是否待确认、结果。 */
export function ToolCallCard({ tool }: ToolCallCardProps) {
  const status = tool.status ?? (tool.output !== undefined ? 'ok' : '调用中')
  return (
    <div className="mb-2 rounded-lg border border-slate-200 bg-white">
      <div className="flex items-center gap-2 border-b border-slate-200 px-3 py-2 text-xs">
        <span className="font-semibold text-slate-700">{tool.name || '工具调用'}</span>
        <span className="text-slate-400">{status}</span>
        {tool.requires_approval ? (
          <span className="rounded bg-amber-100 px-1.5 py-0.5 text-amber-700">待确认</span>
        ) : null}
      </div>
      {tool.arguments ? (
        <pre className="overflow-x-auto px-3 py-2 text-xs text-slate-600">
          <code>{tool.arguments}</code>
        </pre>
      ) : null}
      {tool.output !== undefined ? (
        <pre className="overflow-x-auto border-t border-slate-200 px-3 py-2 text-xs text-slate-600">
          <code>{safeStringify(tool.output)}</code>
        </pre>
      ) : null}
    </div>
  )
}

function safeStringify(value: unknown): string {
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

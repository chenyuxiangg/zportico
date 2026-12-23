import { FolderPlus, Settings, Sparkles } from 'lucide-react'

interface EmptyStateProps {
  /** 把一句示例填进输入框（不直接发送，用户可以改）。 */
  onPickSuggestion: (text: string) => void
  onCreateProject: () => void
  onOpenSettings: () => void
  /** 当前是否至少有一个可用模型（没配密钥的厂商不算）。 */
  modelReady: boolean
}

const SUGGESTIONS = [
  '先梳理这个仓库的结构，列出关键模块与入口',
  '跑一遍测试，定位并修掉失败的用例',
  '审查当前分支的改动，指出风险点',
]

/**
 * 空会话引导。
 *
 * 之前只有一行「开始一段对话」，第一次用的人不知道能做什么、也不知道
 * 模型/工作区在哪配。这里给三条起点、一个项目入口和一个模型状态提示。
 */
export function EmptyState({
  onPickSuggestion,
  onCreateProject,
  onOpenSettings,
  modelReady,
}: EmptyStateProps) {
  return (
    <div className="mx-auto mt-10 w-full max-w-lg px-2 pb-6 text-center">
      <div className="mx-auto mb-3 flex h-10 w-10 items-center justify-center rounded-[12px] bg-accent-soft">
        <Sparkles className="h-5 w-5 text-accent" strokeWidth={1.8} aria-hidden="true" />
      </div>
      <p className="text-15 font-medium text-ink">开始一段对话</p>
      <p className="mt-1 text-13 leading-relaxed text-ink-3">
        可以直接描述需求，也可以从下面挑一个起点。选中后还能继续修改再发。
      </p>

      {!modelReady ? (
        <div className="mt-4 rounded-[var(--radius-card)] border border-warn/30 bg-warn-soft px-3 py-2.5 text-left">
          <p className="text-13 font-medium text-warn">还没有可用模型</p>
          <p className="mt-0.5 text-12 leading-relaxed text-ink-2">
            到设置里填一个厂商的 API key，保存后模型选择器才会出现可选型号。
          </p>
          <button
            type="button"
            onClick={onOpenSettings}
            className="mt-2 inline-flex h-8 items-center gap-1.5 rounded-[7px] border border-line-strong bg-surface px-2.5 text-12 text-ink-2 hover:bg-surface-2"
          >
            <Settings className="h-3.5 w-3.5" aria-hidden="true" />
            去配置模型
          </button>
        </div>
      ) : null}

      <ul className="mt-4 flex flex-col gap-1.5 text-left">
        {SUGGESTIONS.map((text) => (
          <li key={text}>
            <button
              type="button"
              onClick={() => onPickSuggestion(text)}
              className="flex w-full items-center gap-2 rounded-[var(--radius-control)] border border-line bg-surface px-3 py-2.5 text-left text-13 text-ink-2 shadow-card transition-colors hover:border-line-strong hover:text-ink"
            >
              <Sparkles className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.6} aria-hidden="true" />
              <span className="min-w-0 flex-1">{text}</span>
            </button>
          </li>
        ))}
      </ul>

      <div className="mt-4 flex flex-wrap items-center justify-center gap-2 text-12 text-ink-3">
        <span>需要文件与 worktree？</span>
        <button
          type="button"
          onClick={onCreateProject}
          className="inline-flex items-center gap-1 rounded-[6px] px-1.5 py-0.5 text-accent hover:bg-accent-soft"
        >
          <FolderPlus className="h-3.5 w-3.5" aria-hidden="true" />
          新建项目
        </button>
      </div>
    </div>
  )
}

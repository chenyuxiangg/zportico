interface UndoToastProps {
  text: string
  onUndo: () => void
  onDismiss?: () => void
}

/** 延迟删除的撤销条：删除先不落库，6 秒内可以反悔。 */
export function UndoToast({ text, onUndo, onDismiss }: UndoToastProps) {
  return (
    <div
      role="status"
      className="fixed bottom-[calc(4.5rem+env(safe-area-inset-bottom))] left-1/2 z-50 flex w-[min(420px,calc(100vw-1.5rem))] -translate-x-1/2 items-center gap-3 rounded-[var(--radius-control)] border border-line-strong bg-surface px-3 py-2 text-13 text-ink shadow-pop"
    >
      <span className="min-w-0 flex-1 truncate">{text}</span>
      <button
        type="button"
        onClick={onUndo}
        className="shrink-0 rounded px-2 py-0.5 font-medium text-accent hover:bg-accent-soft"
      >
        撤销
      </button>
      {onDismiss ? (
        <button
          type="button"
          onClick={onDismiss}
          aria-label="关闭提示"
          className="shrink-0 rounded px-1 text-ink-3 hover:bg-surface-2 hover:text-ink"
        >
          ×
        </button>
      ) : null}
    </div>
  )
}

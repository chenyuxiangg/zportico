import { useState } from 'react'

import { ChevronIcon } from '../../components/icons'

interface ReasoningBlockProps {
  content: string
}

/** 推理内容：默认收起，可展开。 */
export function ReasoningBlock({ content }: ReasoningBlockProps) {
  const [open, setOpen] = useState(false)
  if (!content) return null
  return (
    <details
      open={open}
      onToggle={(event) => setOpen((event.target as HTMLDetailsElement).open)}
      className="mb-2 rounded-[var(--radius-card)] border border-line bg-surface-2"
    >
      <summary className="flex cursor-pointer select-none items-center gap-1 px-3 py-2 text-[11px] font-medium text-ink-3">
        <ChevronIcon className={`h-3.5 w-3.5 transition-transform ${open ? 'rotate-180' : ''}`} />
        推理过程
      </summary>
      <div className="whitespace-pre-wrap border-t border-line px-3 py-2 text-[11.5px] leading-relaxed text-ink-2">
        {content}
      </div>
    </details>
  )
}

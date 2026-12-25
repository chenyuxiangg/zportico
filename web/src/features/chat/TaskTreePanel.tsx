import { useState } from 'react'

import { ChevronDown, ChevronRight } from 'lucide-react'

import type { TodoItem } from '../../api/types'
import { buildTaskTree, taskProgress, type TaskNode } from './taskTree'

const STATUS_MARK: Record<TodoItem['status'], string> = {
  pending: '○',
  in_progress: '◐',
  completed: '●',
}

function TaskRow({ node, depth }: { node: TaskNode; depth: number }) {
  const [open, setOpen] = useState(depth < 1)
  const hasChildren = node.children.length > 0
  return (
    <li>
      <div
        className="flex min-w-0 items-start gap-1.5 py-0.5 text-12 text-ink-2"
        style={{ paddingLeft: `${Math.min(depth, 8) * 14}px` }}
      >
        <button
          type="button"
          onClick={() => setOpen((value) => !value)}
          className={`mt-0.5 shrink-0 ${hasChildren ? 'visible' : 'invisible'}`}
          aria-label={open ? '收起子任务' : '展开子任务'}
        >
          {open ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
        </button>
        <span className={node.status === 'completed' ? 'text-ok' : node.status === 'in_progress' ? 'text-accent' : 'text-ink-3'}>
          {STATUS_MARK[node.status]}
        </span>
        <span className={`min-w-0 flex-1 ${node.status === 'completed' ? 'text-ink-3 line-through' : ''}`}>
          {node.content}
        </span>
      </div>
      {hasChildren && open ? (
        <ul>
          {node.children.map((child) => (
            <TaskRow key={child.id} node={child} depth={depth + 1} />
          ))}
        </ul>
      ) : null}
    </li>
  )
}

/** 会话任务树：模型拆分出的任务/子任务与完成进度。 */
export function TaskTreePanel({ items }: { items: TodoItem[] }) {
  const [open, setOpen] = useState(true)
  if (items.length === 0) return null
  const roots = buildTaskTree(items)
  const progress = taskProgress(items)
  return (
    <div role="status" className="border-b border-line bg-surface-2 text-11.5 text-ink-3">
      {/* 分隔条本身通栏（它是输入区的上边界），但内容要和输入框同宽居中：
          任务框比输入框宽出一大截会显得很突兀（尤其在宽屏上）。
          `px-3 md:px-4` + `max-w-3xl` 与 Composer 的外层包装一字不差，
          两边的左右边缘正好对齐。 */}
      <div className="px-3 md:px-4">
        <div className="mx-auto w-full max-w-3xl py-1.5">
          <button
            type="button"
            onClick={() => setOpen((value) => !value)}
            className="flex w-full items-center gap-2 text-left"
          >
            <span className="shrink-0 font-medium text-ink-2">任务</span>
            <span className="shrink-0">
              {progress.completed}/{progress.total}
            </span>
            <span className="h-1.5 min-w-0 flex-1 overflow-hidden rounded-full bg-line">
              <span
                className="block h-full rounded-full bg-accent"
                style={{ width: `${progress.percent}%` }}
              />
            </span>
            <span className="shrink-0">{progress.percent}%</span>
            {open ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
          </button>
          {open ? (
            <ul className="mt-1 max-h-48 overflow-y-auto">
              {roots.map((node) => (
                <TaskRow key={node.id} node={node} depth={0} />
              ))}
            </ul>
          ) : null}
        </div>
      </div>
    </div>
  )
}

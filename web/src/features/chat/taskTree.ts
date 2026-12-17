import type { TodoItem } from '../../api/types'

export interface TaskNode extends TodoItem {
  children: TaskNode[]
}

/** 把扁平 parent_id 列表还原成树；悬空 parent 按顶层处理，避免 UI 丢任务。 */
export function buildTaskTree(items: TodoItem[]): TaskNode[] {
  const nodes = new Map<string, TaskNode>()
  for (const item of items) nodes.set(item.id, { ...item, children: [] })
  const roots: TaskNode[] = []
  for (const node of nodes.values()) {
    const parent = node.parent_id ? nodes.get(node.parent_id) : undefined
    if (parent && parent !== node) parent.children.push(node)
    else roots.push(node)
  }
  return roots
}

export function taskProgress(items: TodoItem[]): { completed: number; total: number; percent: number } {
  const total = items.length
  const completed = items.filter((item) => item.status === 'completed').length
  return { completed, total, percent: total === 0 ? 0 : Math.round((completed / total) * 100) }
}

import { describe, expect, it } from 'vitest'

import type { TodoItem } from '../../api/types'
import { buildTaskTree, taskProgress } from './taskTree'

function todo(id: string, parent_id: string | null, status: TodoItem['status'] = 'pending'): TodoItem {
  return { id, content: id, status, parent_id, weight: 1 }
}

describe('taskTree', () => {
  it('builds nested tasks from parent_id', () => {
    const roots = buildTaskTree([
      todo('a', null),
      todo('a1', 'a'),
      todo('a2', 'a'),
      todo('b', null),
      todo('a1x', 'a1'),
    ])
    expect(roots.map((item) => item.id)).toEqual(['a', 'b'])
    expect(roots[0].children.map((item) => item.id)).toEqual(['a1', 'a2'])
    expect(roots[0].children[0].children[0].id).toBe('a1x')
  })

  it('treats a dangling parent as a root instead of dropping it', () => {
    const roots = buildTaskTree([todo('orphan', 'missing')])
    expect(roots.map((item) => item.id)).toEqual(['orphan'])
  })

  it('reports completed/total progress', () => {
    expect(taskProgress([todo('a', null, 'completed'), todo('b', null)])).toEqual({
      completed: 1,
      total: 2,
      percent: 50,
    })
  })
})

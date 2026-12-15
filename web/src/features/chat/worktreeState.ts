import type { Session, WorktreeStatusResponse } from '../../api/types'

/**
 * worktree 状态的单一判定口径。
 *
 * 会话记录里的 `worktree_status` 是后端缓存的快照，而 `GET /worktrees` 的
 * `status` 是 git 现状。两者不一致时以 git 为准：一次 ship 会把会话记成
 * `merged`，同一会话继续开发产生新提交后它仍然是 `merged`，界面不能因此一直
 * 说「已合并」、也不要因为徽标消失让用户以为分支没了。
 */

type WorktreeSession = Pick<Session, 'branch' | 'worktree_status'>

/** 会话是否挂着 worktree（有分支且状态是 active/merged）——决定右栏能不能看 Worktree。 */
export function hasWorktree(session?: WorktreeSession | null): session is WorktreeSession & {
  branch: string
} {
  if (!session?.branch) return false
  return session.worktree_status === 'active' || session.worktree_status === 'merged'
}

/** 是否已经没有待合并的提交：有 git 现状就看现状，否则退回会话缓存。 */
export function isWorktreeMerged(
  session: WorktreeSession | null | undefined,
  status?: WorktreeStatusResponse | null,
): boolean {
  if (status) return status.status === 'merged'
  return session?.worktree_status === 'merged'
}

/** 合并目标分支名（右栏提示用）；没有 git 现状时退回 main。 */
export function worktreeTarget(
  status?: WorktreeStatusResponse | null,
  fallback = 'main',
): string {
  const target = status?.target?.trim()
  return target || fallback
}

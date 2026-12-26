/**
 * 归档分组：把「周目录 + 归档会话」拼成侧栏要显示的结构。
 *
 * 目录只由系统创建（每周日 23:00 北京时间自动归档），所以这里没有「新建目录」，
 * 只有把接口返回的两份数据对齐：空目录不显示（会话被移出归档后目录就没意义了），
 * 找不到目录的会话也不显示（否则会出现一行没有归属的孤儿）。
 */

import type { QueryClient } from '@tanstack/react-query'

import type { Session, SessionFolder } from '../../api/types'

/**
 * 会话列表相关的三条查询一起失效：活跃列表、归档会话、归档目录。
 *
 * 三者必须同进同退的原因：用户重新对话会让会话**从归档里移出来**，
 * 只刷新活跃列表的话，同一行会同时出现在活跃区和归档区（或哪都不出现）。
 */
export function invalidateSessionLists(queryClient: QueryClient): Promise<void> {
  return Promise.all([
    queryClient.invalidateQueries({ queryKey: ['sessions'] }),
    queryClient.invalidateQueries({ queryKey: ['sessions-archived'] }),
    queryClient.invalidateQueries({ queryKey: ['session-folders'] }),
  ]).then(() => undefined)
}

export interface ArchiveGroup {
  folder: SessionFolder
  sessions: Session[]
}

/** 会话按目录归组，目录按 period_start（新的在前）排序；组内按最后对话时间倒序。 */
export function groupArchives(
  folders: SessionFolder[],
  sessions: Session[],
): ArchiveGroup[] {
  const byFolder = new Map<string, Session[]>()
  for (const session of sessions) {
    const folderId = session.folder_id
    if (!folderId) continue
    const bucket = byFolder.get(folderId)
    if (bucket) bucket.push(session)
    else byFolder.set(folderId, [session])
  }
  const groups: ArchiveGroup[] = []
  for (const folder of folders) {
    const items = byFolder.get(folder.id)
    if (!items || items.length === 0) continue
    groups.push({
      folder,
      sessions: [...items].sort((a, b) => (a.updated_at < b.updated_at ? 1 : -1)),
    })
  }
  // 目录本身已经由服务端按时间倒序返回；这里再排一次，免得测试/旧缓存顺序不同。
  groups.sort((a, b) => {
    const left = a.folder.period_start ?? a.folder.created_at
    const right = b.folder.period_start ?? b.folder.created_at
    if (left === right) return a.folder.key < b.folder.key ? 1 : -1
    return left < right ? 1 : -1
  })
  return groups
}

/** 归档区的计数文案：`12 个会话 · 3 个周目录`。 */
export function archiveSummary(groups: ArchiveGroup[]): string {
  const sessions = groups.reduce((total, group) => total + group.sessions.length, 0)
  return `${sessions} 个会话 · ${groups.length} 个周目录`
}

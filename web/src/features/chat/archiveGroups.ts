/**
 * 归档分组：把「周目录 + 项目目录 + 归档会话」拼成侧栏要显示的三级结构。
 *
 * 目录只由系统创建（每周日 23:00 北京时间自动归档），所以这里没有「新建目录」，
 * 只有把接口返回的两份数据对齐：
 *
 *   周（第一层） → 项目（第二层） → 会话（第三层）
 *
 * 空目录不显示（会话被移出归档后目录就没意义了），找不到目录的会话也不显示
 * （否则会出现一行没有归属的孤儿）。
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

/** 第二层：某一周里的一个项目（无项目的会话 label 为「普通对话」）。 */
export interface ArchiveProjectGroup {
  folder: SessionFolder
  sessions: Session[]
}

/** 第一层：一周，下面按项目分组。 */
export interface ArchiveWeekGroup {
  folder: SessionFolder
  projects: ArchiveProjectGroup[]
  /** 这一周里的会话总数（折叠时也显示）。 */
  sessionCount: number
}

function byUpdatedDesc(sessions: Session[]): Session[] {
  return [...sessions].sort((a, b) => (a.updated_at < b.updated_at ? 1 : -1))
}

/** 周目录排序键：period_start（周一日期）优先，退回 created_at / key。 */
function weekOrder(folder: SessionFolder): string {
  return folder.period_start ?? folder.created_at
}

/**
 * 拼成「周 → 项目 → 会话」。
 *
 * `folders` 是全量目录（周目录 + 项目目录，接口默认一次给完）：周目录靠
 * `parent_id === null` 认，项目目录靠 `parent_id` 挂到对应周上。会话按
 * `folder_id` 挂在项目目录上——所以只有第二层的会话会被显示，挂在周目录上的
 * （理论上不会有）会被忽略。
 */
export function groupArchives(
  folders: SessionFolder[],
  sessions: Session[],
): ArchiveWeekGroup[] {
  const weeks = new Map<string, SessionFolder>()
  const projectsByWeek = new Map<string, SessionFolder[]>()
  for (const folder of folders) {
    if (folder.parent_id) {
      const siblings = projectsByWeek.get(folder.parent_id)
      if (siblings) siblings.push(folder)
      else projectsByWeek.set(folder.parent_id, [folder])
    } else {
      weeks.set(folder.id, folder)
    }
  }

  const byFolder = new Map<string, Session[]>()
  for (const session of sessions) {
    const folderId = session.folder_id
    if (!folderId) continue
    const bucket = byFolder.get(folderId)
    if (bucket) bucket.push(session)
    else byFolder.set(folderId, [session])
  }

  const groups: ArchiveWeekGroup[] = []
  for (const week of weeks.values()) {
    const projects: ArchiveProjectGroup[] = []
    for (const folder of projectsByWeek.get(week.id) ?? []) {
      const items = byFolder.get(folder.id)
      if (!items || items.length === 0) continue
      projects.push({ folder, sessions: byUpdatedDesc(items) })
    }
    if (projects.length === 0) continue
    // 项目目录：普通对话（scope === ''）排最后，其余按名字排，稳定且好找。
    projects.sort((a, b) => {
      const left = a.folder.scope === '' ? 1 : 0
      const right = b.folder.scope === '' ? 1 : 0
      if (left !== right) return left - right
      return a.folder.label.localeCompare(b.folder.label, 'zh-Hans-CN')
    })
    groups.push({
      folder: week,
      projects,
      sessionCount: projects.reduce((total, project) => total + project.sessions.length, 0),
    })
  }

  // 目录本身已经由服务端按时间倒序返回；这里再排一次，免得测试/旧缓存顺序不同。
  groups.sort((a, b) => {
    const left = weekOrder(a.folder)
    const right = weekOrder(b.folder)
    if (left === right) return a.folder.key < b.folder.key ? 1 : -1
    return left < right ? 1 : -1
  })
  return groups
}

/** 归档区的计数文案：`12 个会话 · 3 周 · 5 个项目`。 */
export function archiveSummary(groups: ArchiveWeekGroup[]): string {
  const sessions = groups.reduce((total, group) => total + group.sessionCount, 0)
  const projects = groups.reduce((total, group) => total + group.projects.length, 0)
  return `${sessions} 个会话 · ${groups.length} 周 · ${projects} 个项目`
}

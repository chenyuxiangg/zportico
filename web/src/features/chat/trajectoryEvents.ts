import { api } from '../../api/client'
import type { SessionEvent } from '../../api/types'

interface EventPage {
  items: SessionEvent[]
  next_cursor: string | null
}

type ListPage = (
  sessionId: string,
  opts: { limit?: number; cursor?: string },
) => Promise<EventPage>

/** 单页 200，后端一次最多返回 200；循环翻页直到没有 next_cursor。 */
const PAGE_SIZE = 200
const MAX_PAGES = 200

/**
 * 取完整事件流：轨迹不能只取前几页，否则多轮会话会被截断。
 * 10 轮常见 1000+ 条事件，旧实现 5 页上限会少显示若干轮。
 */
export async function fetchTrajectoryEvents(
  sessionId: string,
  listPage: ListPage = api.listEvents,
  maxPages: number = MAX_PAGES,
): Promise<SessionEvent[]> {
  const items: SessionEvent[] = []
  let cursor: string | undefined
  for (let page = 0; page < maxPages; page += 1) {
    const data = await listPage(sessionId, { limit: PAGE_SIZE, cursor })
    items.push(...data.items)
    if (!data.next_cursor) return items
    cursor = data.next_cursor
  }
  return items
}

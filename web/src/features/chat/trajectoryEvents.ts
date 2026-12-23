import { api } from '../../api/client'
import type { SessionEvent } from '../../api/types'

interface EventPage {
  items: SessionEvent[]
  next_cursor: string | null
}

type ListPage = (
  sessionId: string,
  opts: { limit?: number; cursor?: string; types?: string },
) => Promise<EventPage>

/** 单页 200，后端一次最多返回 200；循环翻页直到没有 next_cursor。 */
const PAGE_SIZE = 200
/** 50 页 = 1 万条事件；再多就不是「看轨迹」而是拖垮浏览器了。 */
const MAX_PAGES = 50

/** 达到这个条数说明轨迹被上限截断，界面要明确告知。 */
export const TRAJECTORY_MAX_EVENTS = PAGE_SIZE * MAX_PAGES

/** 只拉轨迹账本需要的事件，避免把 token 级 SSE 全量读进浏览器。 */
export const TRAJECTORY_EVENT_TYPES = [
  'turn.context',
  'turn.start',
  'step.start',
  'step.end',
  'tool.call',
  'tool.result',
  'turn.end',
  'request.bound',
  'context.compacted',
].join(',')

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
    const data = await listPage(sessionId, {
      limit: PAGE_SIZE,
      cursor,
      types: TRAJECTORY_EVENT_TYPES,
    })
    items.push(...data.items)
    if (!data.next_cursor) return items
    cursor = data.next_cursor
  }
  return items
}

import type { Message } from '../../api/types'

/**
 * 把「更早加载的一页」拼到最新一页前面。
 *
 * 两页可能重叠（翻页期间新消息落库、或游标边界正好压同一条），按 id 去重；
 * 顺序固定为「更早 → 最新」，保证轮次分隔与锚点仍然是从上到下递增。
 */
export function mergeEarlierMessages(earlier: Message[], latest: Message[]): Message[] {
  if (earlier.length === 0) return latest
  const laterIds = new Set(latest.map((message) => message.id))
  const head = earlier.filter((message) => !laterIds.has(message.id))
  return [...head, ...latest]
}

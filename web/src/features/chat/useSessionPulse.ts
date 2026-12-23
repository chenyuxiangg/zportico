import { useQuery } from '@tanstack/react-query'

import { api } from '../../api/client'
import { useDocumentVisible } from '../../lib/useDocumentVisible'

/**
 * 会话级状态轮询：一次拿 status / inbox / 审批 / 提问 / goal / todos。
 *
 * 以前这是 6 条独立轮询（2–5 秒各一条），空闲时每分钟上百个请求；
 * 合并后 2–6 秒一条，页面在后台时完全停掉。
 */
export function useSessionPulse(sessionId: string | null) {
  const visible = useDocumentVisible()
  return useQuery({
    queryKey: ['pulse', sessionId],
    queryFn: () => api.sessionPulse(sessionId ?? ''),
    enabled: Boolean(sessionId),
    retry: false,
    refetchInterval: (query) => {
      if (!visible) return false
      const running = query.state.data?.status.running ?? false
      return running ? 2_000 : 6_000
    },
  })
}

/** 跨会话待处理项：顶栏待办中心用，页面在后台时暂停。 */
export function usePendingCenter(enabled = true) {
  const visible = useDocumentVisible()
  return useQuery({
    queryKey: ['pending'],
    queryFn: api.pending,
    enabled,
    retry: false,
    refetchInterval: visible ? 5_000 : false,
  })
}

import { QueryClient } from '@tanstack/react-query'

/** 全局 QueryClient：服务端数据的缓存与失效都走它。 */
export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
      staleTime: 10_000,
    },
  },
})

import { useEffect, useState } from 'react'

/**
 * 页面是否在前台。
 *
 * 轮询/同步流在后台标签页里没有任何用户价值，却会一直消耗电量和网关请求；
 * 这个 hook 让调用方在 `document.visibilityState !== 'visible'` 时把
 * refetchInterval 关掉。回到前台时先触发一次重渲染，轮询自然恢复。
 */
export function useDocumentVisible(): boolean {
  const [visible, setVisible] = useState(
    () => typeof document === 'undefined' || document.visibilityState === 'visible',
  )

  useEffect(() => {
    if (typeof document === 'undefined') return
    const onChange = () => setVisible(document.visibilityState === 'visible')
    document.addEventListener('visibilitychange', onChange)
    onChange()
    return () => document.removeEventListener('visibilitychange', onChange)
  }, [])

  return visible
}

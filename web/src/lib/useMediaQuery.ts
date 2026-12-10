import { useEffect, useState } from 'react'

/** 响应式断点：手机（<768px）单列布局的判定。 */
export const MOBILE_QUERY = '(max-width: 767px)'

/** 订阅 matchMedia；SSR / 无 matchMedia 环境返回 false。 */
export function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false
    return window.matchMedia(query).matches
  })

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
    const media = window.matchMedia(query)
    const onChange = () => setMatches(media.matches)
    onChange()
    media.addEventListener('change', onChange)
    return () => media.removeEventListener('change', onChange)
  }, [query])

  return matches
}

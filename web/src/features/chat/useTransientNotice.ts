import { useCallback, useRef, useState } from 'react'

export interface TransientNotice {
  /** 递增标识：同一句提示再次触发时用它换 key，让提示条重新计时 */
  id: number
  text: string
}

/**
 * 一次性提示的状态容器。
 *
 * 只做三件事：记下当前提示、给它一个自增 id、清空。渐显/渐隐的生命周期交给
 * `NoticeBar`（它按 `noticeTiming.ts` 的时序自己推进），所以这里不含定时器，
 * 换句话说过期提示的「墓碑」只存在于组件里，不需要在页面级再加一层清理逻辑。
 *
 * id 的意义：`syncProject` 连点两次、站点提示文案相同时，如果只按字符串比较，
 * React 认为状态没变、`NoticeBar` 不会重启计时，第二条提示就会「没出现」；
 * 每次 show 换 id，配合 `<NoticeBar key={notice.id}>` 就能重新渐显。
 */
export function useTransientNotice(): [
  TransientNotice | null,
  (text: string | null) => void,
] {
  const [notice, setNotice] = useState<TransientNotice | null>(null)
  const nextId = useRef(1)

  const show = useCallback((text: string | null) => {
    if (text === null) {
      setNotice(null)
      return
    }
    const id = nextId.current
    nextId.current += 1
    setNotice({ id, text })
  }, [])

  return [notice, show]
}

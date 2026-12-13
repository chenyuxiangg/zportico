import { create } from 'zustand'
import { persist } from 'zustand/middleware'

/** 一个会话的阅读位置：哪一轮 + 轮内偏移（px）。 */
export interface ScrollAnchor {
  turnId: string
  offset: number
}

export interface ScrollAnchorState {
  /** 会话 id → 阅读位置。刷新后回到原处，而不是被拽回最新。 */
  anchors: Record<string, ScrollAnchor>
  setAnchor: (sessionId: string, anchor: ScrollAnchor) => void
  clearAnchor: (sessionId: string) => void
}

/** 单独一把 key：布局偏好（ade.ui）与阅读位置互不影响，各存各的。 */
export const SCROLL_ANCHOR_STORAGE_KEY = 'ade.reading'

/**
 * 阅读位置单独一个 store。
 *
 * 放在 `uiStore` 里会和别人的布局改动挤在同一个文件中，合并时天天冲突；
 * 而且滚动会以几十毫秒的粒度写它，没必要每次都抖动布局订阅者。
 */
export const useScrollAnchorStore = create<ScrollAnchorState>()(
  persist(
    (set) => ({
      anchors: {},
      setAnchor: (sessionId, anchor) =>
        set((state) => {
          const previous = state.anchors[sessionId]
          // 滚动事件很密：位置没变就原样返回，避免无意义的重渲染。
          if (previous && previous.turnId === anchor.turnId && previous.offset === anchor.offset) {
            return state
          }
          return { anchors: { ...state.anchors, [sessionId]: anchor } }
        }),
      clearAnchor: (sessionId) =>
        set((state) => {
          if (!(sessionId in state.anchors)) return state
          const next = { ...state.anchors }
          delete next[sessionId]
          return { anchors: next }
        }),
    }),
    { name: SCROLL_ANCHOR_STORAGE_KEY },
  ),
)

/** 读一次当前快照（用于「切会话那一刻」取锚点，不需要订阅）。 */
export const readScrollAnchor = (sessionId: string | null): ScrollAnchor | null =>
  sessionId ? (useScrollAnchorStore.getState().anchors[sessionId] ?? null) : null

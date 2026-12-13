import { create } from 'zustand'
import { persist } from 'zustand/middleware'

/** 界面状态：草稿、侧栏开关、当前会话、当前模型、阅读位置。 */
export interface UiState {
  /** 输入框草稿（按会话切换时各自保留）。 */
  drafts: Record<string, string>
  sidebarOpen: boolean
  activeSessionId: string | null
  selectedModel: string | null
  /** 每个会话上次读到的那一轮与偏移（刷新后回到原处，而不是被拽回最新）。 */
  scrollAnchors: Record<string, { turnId: string; offset: number }>
  setDraft: (sessionId: string | null, text: string) => void
  toggleSidebar: () => void
  setSidebarOpen: (open: boolean) => void
  setActiveSessionId: (id: string | null) => void
  setSelectedModel: (model: string | null) => void
  setScrollAnchor: (sessionId: string, anchor: { turnId: string; offset: number }) => void
  clearScrollAnchor: (sessionId: string) => void
}

/** 草稿按会话分开存；还没建会话时用这个键。 */
export const draftKey = (sessionId: string | null) => sessionId ?? '__new__'

/** 刷新后要恢复的只有选择和布局；草稿留内存即可。 */
export const UI_STORAGE_KEY = 'ade.ui'

export const useUiStore = create<UiState>()(
  persist(
    (set) => ({
      drafts: {},
      sidebarOpen: true,
      activeSessionId: null,
      selectedModel: null,
      scrollAnchors: {},
      setDraft: (sessionId, text) =>
        set((state) => ({ drafts: { ...state.drafts, [draftKey(sessionId)]: text } })),
      toggleSidebar: () => set((state) => ({ sidebarOpen: !state.sidebarOpen })),
      setSidebarOpen: (open) => set({ sidebarOpen: open }),
      setActiveSessionId: (id) => set({ activeSessionId: id }),
      setSelectedModel: (model) => set({ selectedModel: model }),
      setScrollAnchor: (sessionId, anchor) =>
        set((state) => {
          const previous = state.scrollAnchors[sessionId]
          if (previous && previous.turnId === anchor.turnId && previous.offset === anchor.offset) {
            return state
          }
          return { scrollAnchors: { ...state.scrollAnchors, [sessionId]: anchor } }
        }),
      clearScrollAnchor: (sessionId) =>
        set((state) => {
          if (!(sessionId in state.scrollAnchors)) return state
          const next = { ...state.scrollAnchors }
          delete next[sessionId]
          return { scrollAnchors: next }
        }),
    }),
    {
      name: UI_STORAGE_KEY,
      partialize: (state) => ({
        activeSessionId: state.activeSessionId,
        selectedModel: state.selectedModel,
        sidebarOpen: state.sidebarOpen,
        scrollAnchors: state.scrollAnchors,
      }),
    },
  ),
)

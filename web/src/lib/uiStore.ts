import { create } from 'zustand'
import { persist } from 'zustand/middleware'

/** 界面状态：草稿、侧栏开关、当前会话、当前模型。 */
export interface UiState {
  /** 输入框草稿（按会话切换时各自保留）。 */
  drafts: Record<string, string>
  sidebarOpen: boolean
  activeSessionId: string | null
  selectedModel: string | null
  setDraft: (sessionId: string | null, text: string) => void
  toggleSidebar: () => void
  setSidebarOpen: (open: boolean) => void
  setActiveSessionId: (id: string | null) => void
  setSelectedModel: (model: string | null) => void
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
      setDraft: (sessionId, text) =>
        set((state) => ({ drafts: { ...state.drafts, [draftKey(sessionId)]: text } })),
      toggleSidebar: () => set((state) => ({ sidebarOpen: !state.sidebarOpen })),
      setSidebarOpen: (open) => set({ sidebarOpen: open }),
      setActiveSessionId: (id) => set({ activeSessionId: id }),
      setSelectedModel: (model) => set({ selectedModel: model }),
    }),
    {
      name: UI_STORAGE_KEY,
      partialize: (state) => ({
        activeSessionId: state.activeSessionId,
        selectedModel: state.selectedModel,
        sidebarOpen: state.sidebarOpen,
      }),
    },
  ),
)

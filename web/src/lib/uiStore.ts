import { create } from 'zustand'
import { persist } from 'zustand/middleware'

import { PANEL_DEFAULT, SIDEBAR_DEFAULT } from './layout'

/** 界面状态：草稿、侧栏开关、当前会话、当前模型。 */
export interface UiState {
  /** 输入框草稿（按会话切换时各自保留）。 */
  drafts: Record<string, string>
  sidebarOpen: boolean
  /** 右文件栏是否展开（桌面端）；收起后正文吃满，顶栏按钮可再展开。 */
  panelOpen: boolean
  /** 左会话栏宽度（px）；拖拽条写入，刷新后恢复。 */
  sidebarWidth: number
  /** 右文件栏宽度（px）；拖拽条写入，刷新后恢复。 */
  panelWidth: number
  activeSessionId: string | null
  selectedModel: string | null
  /** 思考强度档位；null = 用厂商默认。 */
  reasoningEffort: string | null
  setDraft: (sessionId: string | null, text: string) => void
  toggleSidebar: () => void
  setSidebarOpen: (open: boolean) => void
  /** 右栏（文件/Worktree）展开收起：桌面端顶栏按钮写入，刷新后恢复。 */
  togglePanel: () => void
  setPanelOpen: (open: boolean) => void
  setSidebarWidth: (width: number) => void
  setPanelWidth: (width: number) => void
  setActiveSessionId: (id: string | null) => void
  setSelectedModel: (model: string | null) => void
  setReasoningEffort: (effort: string | null) => void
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
      panelOpen: true,
      sidebarWidth: SIDEBAR_DEFAULT,
      panelWidth: PANEL_DEFAULT,
      activeSessionId: null,
      selectedModel: null,
      reasoningEffort: null,
      setDraft: (sessionId, text) =>
        set((state) => ({ drafts: { ...state.drafts, [draftKey(sessionId)]: text } })),
      toggleSidebar: () => set((state) => ({ sidebarOpen: !state.sidebarOpen })),
      setSidebarOpen: (open) => set({ sidebarOpen: open }),
      togglePanel: () => set((state) => ({ panelOpen: !state.panelOpen })),
      setPanelOpen: (open) => set({ panelOpen: open }),
      setSidebarWidth: (width) => set({ sidebarWidth: width }),
      setPanelWidth: (width) => set({ panelWidth: width }),
      setActiveSessionId: (id) => set({ activeSessionId: id }),
      setSelectedModel: (model) => set({ selectedModel: model }),
      setReasoningEffort: (effort) => set({ reasoningEffort: effort }),
    }),
    {
      name: UI_STORAGE_KEY,
      partialize: (state) => ({
        activeSessionId: state.activeSessionId,
        selectedModel: state.selectedModel,
        reasoningEffort: state.reasoningEffort,
        sidebarOpen: state.sidebarOpen,
        panelOpen: state.panelOpen,
        sidebarWidth: state.sidebarWidth,
        panelWidth: state.panelWidth,
      }),
    },
  ),
)

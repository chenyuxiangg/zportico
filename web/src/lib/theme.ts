import { create } from 'zustand'

/** 主题模式：跟系统 / 固定浅色 / 固定深色（设计 §4.3「深色」）。 */
export type ThemeMode = 'system' | 'light' | 'dark'
export type ResolvedTheme = 'light' | 'dark'

export const THEME_STORAGE_KEY = 'ade.theme'

const MEDIA_QUERY = '(prefers-color-scheme: dark)'

function systemPrefersDark(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false
  return window.matchMedia(MEDIA_QUERY).matches
}

/** 把模式解析成实际生效的主题。 */
export function resolveTheme(mode: ThemeMode, prefersDark: boolean): ResolvedTheme {
  if (mode === 'system') return prefersDark ? 'dark' : 'light'
  return mode
}

/** 从 localStorage 读模式；非法值回退 system。 */
export function loadThemeMode(storage: Pick<Storage, 'getItem'> | null | undefined): ThemeMode {
  try {
    const raw = storage?.getItem(THEME_STORAGE_KEY)
    if (raw === 'light' || raw === 'dark' || raw === 'system') return raw
  } catch {
    // localStorage 不可用时按默认值走
  }
  return 'system'
}

function saveThemeMode(mode: ThemeMode): void {
  try {
    window.localStorage.setItem(THEME_STORAGE_KEY, mode)
  } catch {
    // 隐私模式等场景忽略
  }
}

/** 把解析后的主题写到 <html data-theme>，CSS 变量按它切换。 */
export function applyTheme(theme: ResolvedTheme): void {
  if (typeof document === 'undefined') return
  document.documentElement.dataset.theme = theme
  document.documentElement.style.colorScheme = theme
}

interface ThemeState {
  mode: ThemeMode
  resolved: ResolvedTheme
  setMode: (mode: ThemeMode) => void
  /** 系统主题变化时由监听器调用。 */
  syncSystem: () => void
}

const initialMode = typeof window === 'undefined' ? 'system' : loadThemeMode(window.localStorage)
const initialResolved = resolveTheme(initialMode, typeof window !== 'undefined' && systemPrefersDark())

export const useThemeStore = create<ThemeState>((set, get) => ({
  mode: initialMode,
  resolved: initialResolved,
  setMode: (mode) => {
    const resolved = resolveTheme(mode, systemPrefersDark())
    applyTheme(resolved)
    saveThemeMode(mode)
    set({ mode, resolved })
  },
  syncSystem: () => {
    if (get().mode !== 'system') return
    const resolved = resolveTheme('system', systemPrefersDark())
    applyTheme(resolved)
    set({ resolved })
  },
}))

/** 应用启动时调用：应用初值并监听系统主题变化。返回取消监听的函数。
 *
 * `?theme=light|dark|system` 是调试/验收用的逃生口（截图、真机对比），
 * 不进 localStorage，刷新页面即失效。
 */
export function initTheme(): () => void {
  if (typeof window !== 'undefined') {
    const requested = new URLSearchParams(window.location.search).get('theme')
    if (requested === 'light' || requested === 'dark' || requested === 'system') {
      useThemeStore.setState({ mode: requested })
    }
  }
  const resolved = resolveTheme(useThemeStore.getState().mode, systemPrefersDark())
  applyTheme(resolved)
  useThemeStore.setState({ resolved })
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return () => {}
  }
  const media = window.matchMedia(MEDIA_QUERY)
  const onChange = () => useThemeStore.getState().syncSystem()
  media.addEventListener('change', onChange)
  return () => media.removeEventListener('change', onChange)
}

/** 三栏布局的宽度约束：拖拽、键盘与持久化共用同一套范围。 */

export const SIDEBAR_DEFAULT = 236
export const SIDEBAR_MIN = 180
export const SIDEBAR_MAX = 420
export const PANEL_DEFAULT = 296
export const PANEL_MIN = 240
export const PANEL_MAX = 560
/** 中间对话区至少留这么宽，避免两侧拖满把正文挤没。 */
export const CENTER_MIN = 360
/** 两条 6px 拖拽条的占位。 */
export const RESIZER_TOTAL = 12
/** 键盘方向键一次调整多少像素。 */
export const RESIZE_STEP = 16

export function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, Math.round(value)))
}

function roomFor(viewportWidth: number, otherWidth: number) {
  return viewportWidth - otherWidth - CENTER_MIN - RESIZER_TOTAL
}

/**
 * 左栏最大宽度。`panelWidth` 传当前右栏实际占位：右栏收起时传 0，
 * 左栏就能一直拖到 SIDEBAR_MAX（不再为看不见的右栏留空间）。
 */
export function maxSidebarWidth(viewportWidth: number, panelWidth: number = PANEL_DEFAULT): number {
  return Math.max(SIDEBAR_MIN, Math.min(SIDEBAR_MAX, roomFor(viewportWidth, panelWidth)))
}

/** 右栏最大宽度；`sidebarWidth` 同理，左栏收起时传 0。 */
export function maxPanelWidth(viewportWidth: number, sidebarWidth: number = SIDEBAR_DEFAULT): number {
  return Math.max(PANEL_MIN, Math.min(PANEL_MAX, roomFor(viewportWidth, sidebarWidth)))
}

/** 左栏宽度：默认/拖动值经视口与右栏宽度约束后返回。 */
export function clampSidebarWidth(
  value: number,
  viewportWidth: number,
  panelWidth: number = PANEL_DEFAULT,
): number {
  const max = maxSidebarWidth(viewportWidth, panelWidth)
  return clamp(value, SIDEBAR_MIN, max)
}

/** 右栏宽度：默认/拖动值经视口与左栏宽度约束后返回。 */
export function clampPanelWidth(
  value: number,
  viewportWidth: number,
  sidebarWidth: number = SIDEBAR_DEFAULT,
): number {
  const max = maxPanelWidth(viewportWidth, sidebarWidth)
  return clamp(value, PANEL_MIN, max)
}

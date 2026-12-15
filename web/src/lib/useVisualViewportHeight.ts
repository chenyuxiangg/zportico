/**
 * 可视视口高度（iOS 专用兜底）。
 *
 * `100dvh` 只跟着地址栏收起/展开变，**不跟键盘**：iOS Safari 弹起键盘时布局视口
 * 仍是整屏，于是 `h-dvh` 的壳子下半截（输入条、挂起审批的按钮行）被键盘压住，
 * 看起来就是「审批超出可视范围」。这里把 `visualViewport.height` 写到
 * `--ade-app-height`，壳子按真正看得见的高度收敛。
 *
 * 只认「键盘」这一种缩小：双指缩放也会改 visualViewport，但那时宽度一起变，
 * 壳子跟着缩会让缩放后的页面塌掉 —— 那种情况不要动。
 *
 * 桌面/不支持的浏览器：变量不写，CSS 回落到 `100dvh`。
 */

import { useEffect } from 'react'

/** 低于这个高度就当成异常值（键盘动画中间帧），不要拿它当壳子高度。 */
const MIN_HEIGHT_PX = 320

/** 键盘弹起至少会吃掉这么多高度；小于它的差异不值得改壳子。 */
const KEYBOARD_MIN_DELTA_PX = 60

/** 缩放判定容差（px）。 */
const ZOOM_TOLERANCE_PX = 2

export const APP_HEIGHT_VAR = '--ade-app-height'

export interface ViewportMetrics {
  /** 布局视口高度（window.innerHeight）。 */
  layoutHeight: number
  layoutWidth: number
  /** visualViewport 高度；拿不到时传 undefined。 */
  visualHeight?: number
  visualWidth?: number
}

/**
 * 壳子该用的高度（px）；`null` 表示按布局视口走（不写变量）。
 *
 * 只有「宽度没变、高度少了至少 60px」才认成键盘弹起。
 */
export function appHeightFor(metrics: ViewportMetrics): number | null {
  const { layoutHeight, layoutWidth, visualHeight, visualWidth } = metrics
  if (!visualHeight || !visualWidth) return null
  if (Math.abs(visualWidth - layoutWidth) > ZOOM_TOLERANCE_PX) return null
  const height = Math.round(visualHeight)
  if (layoutHeight - height < KEYBOARD_MIN_DELTA_PX) return null
  if (height < MIN_HEIGHT_PX) return null
  return height
}

export function useVisualViewportHeight(): void {
  useEffect(() => {
    if (typeof window === 'undefined') return
    const root = document.documentElement
    const viewport = window.visualViewport
    if (!viewport) return

    const apply = () => {
      const height = appHeightFor({
        layoutHeight: window.innerHeight,
        layoutWidth: window.innerWidth,
        visualHeight: viewport.height,
        visualWidth: viewport.width,
      })
      if (height === null) root.style.removeProperty(APP_HEIGHT_VAR)
      else root.style.setProperty(APP_HEIGHT_VAR, `${height}px`)
    }

    apply()
    // resize：键盘弹起/收起、地址栏变化；scroll：Safari 键盘动画期间高度分帧变化
    viewport.addEventListener('resize', apply)
    viewport.addEventListener('scroll', apply)
    window.addEventListener('resize', apply)
    window.addEventListener('orientationchange', apply)
    return () => {
      viewport.removeEventListener('resize', apply)
      viewport.removeEventListener('scroll', apply)
      window.removeEventListener('resize', apply)
      window.removeEventListener('orientationchange', apply)
      root.style.removeProperty(APP_HEIGHT_VAR)
    }
  }, [])
}

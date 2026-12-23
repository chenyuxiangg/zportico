import { useEffect, useRef, type ReactNode } from 'react'
import { createPortal } from 'react-dom'

/**
 * 弹窗原语：把「遮罩 + role=dialog + 焦点陷阱 + Esc + 滚动锁」收在一处。
 *
 * 约定（审计第 9 项）：
 * - 只换外壳，不动内容：标题、按钮、data-testid / aria-label 由调用方保留。
 * - 打开时记录触发元素，焦点落到第一个可聚焦子元素；关掉/卸载时还回去。
 * - Tab / Shift+Tab 在面板内循环，不跑到背后的页面。
 * - Escape 调 onClose；`busy` 或 `dismissible={false}` 时不响应遮罩与 Esc。
 * - 遮罩点击同样受 busy / dismissible 约束。
 * - 打开期间 body overflow hidden（多弹窗叠开时按引用计数恢复）。
 *
 * 弹窗叠弹窗（设置页里再开凭证弹窗）时只有最上层响应 Esc：
 * 每个面板带 data-ade-modal，DOM 顺序即层级顺序（后挂载的在上）。
 */

/** 可聚焦元素：与浏览器 Tab 序列基本一致，排除禁用/隐藏项。 */
export const FOCUSABLE_SELECTOR = [
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[contenteditable="true"]',
  '[tabindex]:not([tabindex="-1"])',
].join(',')

/** 已挂载的面板，DOM 顺序即层级顺序（后挂的在上）。 */
function modalPanels(): HTMLElement[] {
  if (typeof document === 'undefined') return []
  return Array.from(document.querySelectorAll<HTMLElement>('[data-ade-modal]'))
}

/** 容器内可聚焦元素（保持 DOM 顺序）。 */
export function focusableElements(root: ParentNode): HTMLElement[] {
  return Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
    (element) =>
      !element.hasAttribute('disabled') &&
      !element.hasAttribute('hidden') &&
      element.getAttribute('aria-hidden') !== 'true',
  )
}

/** 打开时聚焦：优先第一个可聚焦元素，面板本身不可聚焦时退回到容器。 */
export function focusFirst(root: HTMLElement | null): void {
  if (!root) return
  const target = focusableElements(root)[0] ?? root
  target.focus()
}

/**
 * Tab 的落点：
 * - 焦点在面板内且不在边界 → 交给浏览器（返回 null）；
 * - 在最后一个按 Tab / 在第一个按 Shift+Tab → 回绕到另一端；
 * - 焦点已经跑到面板外（例如点过 body）→ 拉回第一/最后一个。
 */
export function planTabFocus(
  list: readonly HTMLElement[],
  active: Element | null,
  shift: boolean,
): { index: number; target: HTMLElement | null } {
  if (list.length === 0) return { index: -1, target: null }
  const index = active ? list.indexOf(active as HTMLElement) : -1
  if (index === -1) {
    return { index, target: shift ? list[list.length - 1] : list[0] }
  }
  if (shift && index === 0) return { index, target: list[list.length - 1] }
  if (!shift && index === list.length - 1) return { index, target: list[0] }
  return { index, target: null }
}

export interface DismissOptions {
  /** 有写操作在进行：Esc 与遮罩都不关闭。 */
  busy?: boolean
  /** 调用方禁止关闭（例如必须走完的流程）。 */
  dismissible?: boolean
}

/** Escape 是否应该关闭弹窗（busy / dismissible=false 都不关闭）。 */
export function shouldCloseOnEscape(key: string, options: DismissOptions = {}): boolean {
  if (key !== 'Escape') return false
  if (options.dismissible === false) return false
  return !options.busy
}

/** 点击遮罩是否应该关闭弹窗。 */
export function shouldCloseOnBackdrop(options: DismissOptions = {}): boolean {
  if (options.dismissible === false) return false
  return !options.busy
}

export interface ScrollLock {
  lock: () => void
  unlock: () => void
}

/**
 * body 滚动锁：多弹窗叠开时只在最外层真正改样式，最后一个关掉才恢复。
 * 用工厂而不是模块级单例，测试里可以注入假 document。
 */
export function createScrollLock(getDoc: () => Document | null = defaultDocument): ScrollLock {
  let depth = 0
  let saved: string | null = null

  return {
    lock() {
      const doc = getDoc()
      if (!doc) return
      depth += 1
      if (depth > 1) return
      saved = doc.body.style.overflow
      doc.body.style.overflow = 'hidden'
    },
    unlock() {
      if (depth === 0) return
      depth -= 1
      if (depth > 0) return
      const doc = getDoc()
      if (doc) doc.body.style.overflow = saved ?? ''
      saved = null
    },
  }
}

function defaultDocument(): Document | null {
  return typeof document === 'undefined' ? null : document
}

const BODY_SCROLL_LOCK = createScrollLock()

export interface UseModalFocusOptions {
  /** 关闭时传 false 也能安全调用（effect 直接返回）。 */
  open: boolean
  /** 面板容器；没有可聚焦子元素时焦点落在它上面。 */
  containerRef: { readonly current: HTMLElement | null }
  onClose: () => void
  busy?: boolean
  dismissible?: boolean
}

/**
 * 焦点陷阱 + Esc + 滚动锁。Modal 内部用它；还没换成 Modal 的弹窗可以先挂这个。
 * 只负责行为，不渲染任何东西。
 */
export function useModalFocus({
  open,
  containerRef,
  onClose,
  busy = false,
  dismissible = true,
}: UseModalFocusOptions): void {
  const closeRef = useRef(onClose)
  closeRef.current = onClose
  const busyRef = useRef(busy)
  busyRef.current = busy
  const dismissibleRef = useRef(dismissible)
  dismissibleRef.current = dismissible

  useEffect(() => {
    if (!open) return
    const container = containerRef.current
    const previouslyFocused =
      typeof document !== 'undefined' && document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null

    focusFirst(container)
    BODY_SCROLL_LOCK.lock()

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented) return
      // 叠开时只让最上层或焦点所在层响应，避免一次 Esc 关掉两层。
      const panels = modalPanels()
      const isTopmost = container !== null && panels[panels.length - 1] === container
      const ownsFocus =
        container !== null && event.target instanceof Node && container.contains(event.target)
      if (!isTopmost && !ownsFocus) return
      if (event.key === 'Escape') {
        if (
          !shouldCloseOnEscape(event.key, {
            busy: busyRef.current,
            dismissible: dismissibleRef.current,
          })
        ) {
          return
        }
        event.preventDefault()
        event.stopPropagation()
        closeRef.current()
        return
      }
      if (event.key !== 'Tab' || !container) return
      const list = focusableElements(container)
      if (list.length === 0) {
        // 面板自己兜住焦点，避免 Tab 跑到背景页。
        event.preventDefault()
        container.focus()
        return
      }
      const { target } = planTabFocus(list, document.activeElement, event.shiftKey)
      if (target) {
        event.preventDefault()
        target.focus()
      }
    }

    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('keydown', onKeyDown)
      BODY_SCROLL_LOCK.unlock()
      // 触发元素可能已经被移出 DOM（例如点「创建」后列表重绘），那时不抢焦点。
      if (previouslyFocused?.isConnected) previouslyFocused.focus()
    }
  }, [open, containerRef])
}

export interface ModalProps {
  /** 默认 true；false 时不渲染（与条件挂载等价）。 */
  open?: boolean
  /** 无障碍名称：必填，保证读屏能报出弹窗内容。 */
  ariaLabel: string
  onClose: () => void
  /** 创建/保存进行中：遮罩与 Esc 都不关闭。 */
  busy?: boolean
  /** 默认 true；false 时只能用面板内的按钮关闭。 */
  dismissible?: boolean
  /** 点击遮罩是否关闭（默认 true）；原本不支持点遮罩关闭的弹窗传 false。 */
  closeOnBackdrop?: boolean
  /** 遮罩按钮的无障碍名称；默认「关闭」，原有特殊文案的弹窗可覆盖以保持选择器不变。 */
  backdropLabel?: string
  /** 遮罩层样式（定位、层级、内边距）。 */
  overlayClassName?: string
  /** 遮罩视觉（颜色/模糊），默认 bg-black/30。 */
  backdropClassName?: string
  /** 面板样式（宽度、圆角、阴影、内边距、布局）。 */
  className?: string
  children: ReactNode
}

const DEFAULT_OVERLAY = 'fixed inset-0 z-50 flex items-center justify-center p-4'
const DEFAULT_PANEL =
  'relative w-full max-w-lg rounded-[var(--radius-card)] border border-line bg-surface p-5 shadow-pop'

/** 用 portal 渲染到 body，视觉由 className 完全接管。 */
export function Modal({
  open = true,
  ariaLabel,
  onClose,
  busy = false,
  dismissible = true,
  closeOnBackdrop = true,
  backdropLabel = '关闭',
  overlayClassName = DEFAULT_OVERLAY,
  backdropClassName = 'bg-black/30',
  className = DEFAULT_PANEL,
  children,
}: ModalProps) {
  const panelRef = useRef<HTMLDivElement | null>(null)
  useModalFocus({ open, containerRef: panelRef, onClose, busy, dismissible })

  if (!open) return null
  if (typeof document === 'undefined') return null

  const handleBackdropClick = () => {
    if (!closeOnBackdrop) return
    if (shouldCloseOnBackdrop({ busy, dismissible })) onClose()
  }

  return createPortal(
    <div className={overlayClassName}>
      <button
        type="button"
        aria-label={backdropLabel}
        tabIndex={-1}
        onClick={handleBackdropClick}
        className={`absolute inset-0 cursor-default ${backdropClassName}`}
      />
      <div
        ref={panelRef}
        data-ade-modal=""
        role="dialog"
        aria-modal="true"
        aria-label={ariaLabel}
        aria-busy={busy || undefined}
        tabIndex={-1}
        className={`relative ${className}`}
      >
        {children}
      </div>
    </div>,
    document.body,
  )
}

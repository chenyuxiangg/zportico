/**
 * Modal 的行为契约测试。
 *
 * 本仓库的 vitest 跑在 `environment: 'node'`，没有 jsdom / @testing-library/react，
 * 所以这里不挂真实 DOM，而是直接测 Modal 导出的纯逻辑：
 * 初始聚焦、Tab 回绕、Esc / busy / 遮罩的关闭判定、body 滚动锁（注入假 document）。
 * 真实的焦点移动与 effect 时序需要浏览器，由 Playwright E2E 覆盖。
 */
import { describe, expect, it } from 'vitest'

import {
  createScrollLock,
  focusFirst,
  focusableElements,
  planTabFocus,
  shouldCloseOnBackdrop,
  shouldCloseOnEscape,
} from './Modal'

/** 最小可聚焦元素替身：只实现 Modal 用到的 focus / attribute 接口。 */
class FakeElement {
  focused = false
  attrs: Record<string, string>

  constructor(attrs: Record<string, string> = {}) {
    this.attrs = attrs
  }

  focus(): void {
    this.focused = true
  }

  hasAttribute(name: string): boolean {
    return Object.prototype.hasOwnProperty.call(this.attrs, name)
  }

  getAttribute(name: string): string | null {
    return this.attrs[name] ?? null
  }
}

interface FakeContainer {
  focused: boolean
  focus: () => void
  querySelectorAll: () => FakeElement[]
}

function containerWith(elements: FakeElement[]): FakeContainer {
  const container: FakeContainer = {
    focused: false,
    focus() {
      container.focused = true
    },
    querySelectorAll: () => elements,
  }
  return container
}

const asContainer = (container: FakeContainer): HTMLElement => container as unknown as HTMLElement
const asRoot = (container: FakeContainer): ParentNode => container as unknown as ParentNode
const asElement = (element: FakeElement): Element => element as unknown as Element

describe('Modal 打开时的焦点', () => {
  it('聚焦第一个可聚焦子元素，并跳过 disabled / aria-hidden 项', () => {
    const first = new FakeElement()
    const disabled = new FakeElement({ disabled: '' })
    const hidden = new FakeElement({ 'aria-hidden': 'true' })
    const container = containerWith([first, disabled, hidden])

    expect(focusableElements(asRoot(container))).toEqual([first])

    focusFirst(asContainer(container))
    expect(first.focused).toBe(true)
    expect(disabled.focused).toBe(false)
    expect(hidden.focused).toBe(false)
  })

  it('没有可聚焦子元素时焦点落在容器本身（Tab 不会跑到背景页）', () => {
    const container = containerWith([])
    focusFirst(asContainer(container))
    expect(container.focused).toBe(true)
  })
})

describe('Modal 的 Tab 循环', () => {
  const elements = [new FakeElement(), new FakeElement(), new FakeElement()]
  const list = elements as unknown as HTMLElement[]

  it('最后一个按 Tab 回到第一个', () => {
    expect(planTabFocus(list, asElement(elements[2]), false).target).toBe(list[0])
  })

  it('第一个按 Shift+Tab 回到最后一个', () => {
    expect(planTabFocus(list, asElement(elements[0]), true).target).toBe(list[2])
  })

  it('中间位置不拦截，交还给浏览器原生 Tab', () => {
    expect(planTabFocus(list, asElement(elements[1]), false).target).toBeNull()
  })

  it('焦点跑到面板外时拉回第一 / 最后一个', () => {
    expect(planTabFocus(list, null, false).target).toBe(list[0])
    expect(planTabFocus(list, null, true).target).toBe(list[2])
    expect(planTabFocus([], null, false).target).toBeNull()
  })
})

describe('Modal 的关闭条件', () => {
  it('Escape 关闭', () => {
    expect(shouldCloseOnEscape('Escape')).toBe(true)
  })

  it('busy 时 Escape 不关闭（例如 ProjectDialog 正在创建项目）', () => {
    expect(shouldCloseOnEscape('Escape', { busy: true })).toBe(false)
    expect(shouldCloseOnEscape('Escape', { busy: true, dismissible: true })).toBe(false)
  })

  it('dismissible=false 时 Escape 不关闭；其他按键不关闭', () => {
    expect(shouldCloseOnEscape('Escape', { dismissible: false })).toBe(false)
    expect(shouldCloseOnEscape('Enter')).toBe(false)
  })

  it('busy / dismissible=false 时点遮罩不关闭', () => {
    expect(shouldCloseOnBackdrop()).toBe(true)
    expect(shouldCloseOnBackdrop({ busy: true })).toBe(false)
    expect(shouldCloseOnBackdrop({ dismissible: false })).toBe(false)
  })
})

describe('Modal 的 body 滚动锁', () => {
  it('锁住时 overflow hidden，关掉恢复原值，叠开时按引用计数', () => {
    const doc = { body: { style: { overflow: 'scroll' } } } as unknown as Document
    const lock = createScrollLock(() => doc)

    lock.lock()
    expect(doc.body.style.overflow).toBe('hidden')

    // 第二个弹窗叠上来：仍然 hidden
    lock.lock()
    lock.unlock()
    expect(doc.body.style.overflow).toBe('hidden')

    // 最后一个关掉才恢复
    lock.unlock()
    expect(doc.body.style.overflow).toBe('scroll')
  })

  it('没有 document（SSR / node 测试）时安全空转', () => {
    const lock = createScrollLock(() => null)
    expect(() => {
      lock.lock()
      lock.unlock()
    }).not.toThrow()
  })
})

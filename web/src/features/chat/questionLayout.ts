/**
 * 长提问的折叠判断。
 *
 * 抽屉里默认只露 4 行（`line-clamp-4`）；但「有没有被折叠」不能看渲染后的
 * 高度（那要等布局、还会受宽度影响），否则 320px 下短问题也可能被截断却没有
 * 「展开」按钮。这里用字符数 + 显式换行数做稳定判据，组件与单测共用。
 */

/** 超过这个字符数就折叠（约 4 行中文的保守值）。 */
export const QUESTION_COLLAPSE_CHARS = 160

/** 显式换行超过这个行数就折叠（即使用户问题很短）。 */
export const QUESTION_COLLAPSE_LINES = 4

/** 问题是否需要折叠（空问题不折叠，交给占位文案显示）。 */
export function shouldCollapseQuestion(question: string): boolean {
  const text = question ?? ''
  if (!text.trim()) return false
  return (
    text.length > QUESTION_COLLAPSE_CHARS ||
    text.split(/\r?\n/).length > QUESTION_COLLAPSE_LINES
  )
}

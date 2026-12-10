/** 输入框的发送键规则：Enter 发送；Ctrl/Cmd+Enter 换行（交给浏览器默认行为）。 */
export function isSendKey(event: {
  key: string
  ctrlKey?: boolean
  metaKey?: boolean
  isComposing?: boolean
}): boolean {
  if (event.key !== 'Enter') return false
  if (event.isComposing) return false
  return !event.ctrlKey && !event.metaKey
}

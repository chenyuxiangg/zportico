/**
 * 按动画帧合并增量。
 *
 * 流式返回的每个 delta 都触发一次渲染会拖垮浏览器，
 * 这里把增量攒到下一帧再一次性写进状态。
 */

/** 注册一个下一帧回调，返回取消函数。 */
export function scheduleFrame(callback: () => void): () => void {
  if (typeof requestAnimationFrame === 'function') {
    const id = requestAnimationFrame(callback)
    return () => cancelAnimationFrame(id)
  }
  const id = setTimeout(callback, 16)
  return () => clearTimeout(id)
}

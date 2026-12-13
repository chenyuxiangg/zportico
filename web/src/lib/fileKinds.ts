/** 文件类型小工具：预览入口按扩展名判断。 */

export function isHtmlPath(path: string | null | undefined): boolean {
  return typeof path === 'string' && /\.html?$/i.test(path)
}

export function shortPath(path: string, limit = 42): string {
  if (path.length <= limit) return path
  return `…${path.slice(-(limit - 1))}`
}

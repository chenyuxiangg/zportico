/**
 * 应用版本号。
 *
 * 唯一来源是 `src/portico/version.py` 的 `__version__`：`web/vite.config.ts` 在构建时
 * 读那个文件并注入 `__APP_VERSION__`，这里只做一次取值，不再有第二份版本号字面量。
 */
declare const __APP_VERSION__: string

export const APP_VERSION: string =
  typeof __APP_VERSION__ === 'string' && __APP_VERSION__ ? __APP_VERSION__ : 'unknown'

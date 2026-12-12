/** 构建时由 Docker/CI 注入 VITE_APP_VERSION；本地开发回退 package 版本。 */
export const APP_VERSION: string =
  (import.meta.env.VITE_APP_VERSION as string | undefined) || '0.1.0'

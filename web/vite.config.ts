import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

/**
 * 版本号只有一个来源：`src/portico/version.py`（后端与打包都读它）。
 * 这里直接读那个文件，注入 `__APP_VERSION__`，前端不再维护第二份版本号。
 */
function readAppVersion(): string {
  const path = fileURLToPath(new URL('../src/portico/version.py', import.meta.url))
  const match = readFileSync(path, 'utf8').match(/^__version__\s*=\s*["']([^"']+)["']/m)
  if (!match) throw new Error(`无法从 ${path} 读取 __version__`)
  return match[1]
}

const APP_VERSION = readAppVersion()

// 开发时前端跑在 5173，/api 代理到本地网关 8787；
// 生产产物由 web.static 插件同源托管，不需要代理。
export default defineConfig({
  plugins: [react(), tailwindcss()],
  define: {
    // 构建期常量：值来自 src/portico/version.py，见 web/src/lib/version.ts
    __APP_VERSION__: JSON.stringify(APP_VERSION),
  },
  resolve: {
    // 链接式 node_modules（开发机软链、CI 挂载、monorepo 提升）容易解析出两份
    // react / react-dom：两个 dispatcher 并存时 useState 会读到 null，页面白屏。
    // 显式 dedupe，让构建始终只打包一份。
    dedupe: ['react', 'react-dom'],
    preserveSymlinks: false,
  },
  server: {
    port: 5173,
    strictPort: false,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8787',
        changeOrigin: true,
      },
    },
  },
  preview: {
    port: 4173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8787',
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
  },
  test: {
    environment: 'node',
    include: ['src/**/*.test.ts', 'src/**/*.test.tsx'],
  },
})

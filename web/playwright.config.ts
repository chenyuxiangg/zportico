import fs from 'node:fs'

import { defineConfig } from '@playwright/test'

const python = fs.existsSync('../.venv/bin/python') ? '../.venv/bin/python' : 'python'

/** e2e 服务端口：8798 被别的进程占住时用 `E2E_PORT=8799` 换一个。 */
const port = process.env.E2E_PORT || '8798'
const baseURL = `http://127.0.0.1:${port}`

/**
 * 浏览器路径：优先环境变量，其次系统 chromium（容器/CI 镜像里常见），
 * 都没有时才退回 Playwright 的 `chrome` 通道（需要本机装了 Chrome）。
 */
const systemChromium =
  process.env.PLAYWRIGHT_CHROMIUM ||
  ['/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome']
    .find((path) => fs.existsSync(path)) ||
  ''

export default defineConfig({
  testDir: './e2e',
  timeout: 45_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  reporter: [['list']],
  use: {
    baseURL,
    headless: true,
    channel: systemChromium ? undefined : process.env.CI ? undefined : 'chrome',
    trace: 'retain-on-failure',
    launchOptions: {
      args: ['--no-sandbox'],
      executablePath: systemChromium || undefined,
    },
    screenshot: 'only-on-failure',
  },
  webServer: {
    command: `PORTICO_AUTH_PASSWORD=e2e-password E2E_PORT=${port} PYTHONPATH=../src ${python} ../tests/browser/server.py`,
    url: `${baseURL}/api/v1/health`,
    reuseExistingServer: false,
    timeout: 120_000,
  },
})

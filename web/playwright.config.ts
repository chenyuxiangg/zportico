import fs from 'node:fs'

import { defineConfig } from '@playwright/test'

const python = fs.existsSync('../.venv/bin/python') ? '../.venv/bin/python' : 'python'

export default defineConfig({
  testDir: './e2e',
  timeout: 45_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  reporter: [['list']],
  use: {
    baseURL: 'http://127.0.0.1:8798',
    headless: true,
    executablePath: process.env.PLAYWRIGHT_CHROMIUM || undefined,
    channel: process.env.PLAYWRIGHT_CHROMIUM ? undefined : (process.env.CI ? undefined : 'chrome'),
    trace: 'retain-on-failure',
    launchOptions: { args: ['--no-sandbox'] },
    screenshot: 'only-on-failure',
  },
  webServer: {
    command: `PORTICO_AUTH_PASSWORD=e2e-password ${python} ../tests/browser/server.py`,
    url: 'http://127.0.0.1:8798/api/v1/health',
    reuseExistingServer: false,
    timeout: 120_000,
  },
})

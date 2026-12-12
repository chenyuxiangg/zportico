import fs from 'node:fs'

import { defineConfig } from '@playwright/test'

const python = fs.existsSync('../.venv/bin/python') ? '../.venv/bin/python' : 'python'

export default defineConfig({
  testDir: './e2e',
  timeout: 45_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  reporter: [['list']],
  use: {
    baseURL: 'http://127.0.0.1:8798',
    headless: true,
    channel: process.env.PLAYWRIGHT_CHROMIUM ? undefined : (process.env.CI ? undefined : 'chrome'),
    trace: 'retain-on-failure',
    launchOptions: {
      args: ['--no-sandbox'],
      executablePath: process.env.PLAYWRIGHT_CHROMIUM || undefined,
    },
    screenshot: 'only-on-failure',
  },
  webServer: {
    command: `PORTICO_AUTH_PASSWORD=e2e-password PYTHONPATH=../src ${python} ../tests/browser/server.py`,
    url: 'http://127.0.0.1:8798/api/v1/health',
    reuseExistingServer: false,
    timeout: 120_000,
  },
})

import { defineConfig } from '@playwright/test'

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
    channel: process.env.CI ? undefined : 'chrome',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  webServer: {
    command: 'PORTICO_AUTH_PASSWORD=e2e-password ../.venv/bin/python ../tests/browser/server.py',
    url: 'http://127.0.0.1:8798/api/v1/health',
    reuseExistingServer: false,
    timeout: 120_000,
  },
})

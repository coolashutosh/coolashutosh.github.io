import { defineConfig, devices } from '@playwright/test';

const port = Number(process.env.PORT || 4173);
const external = process.env.BASE_URL;

export default defineConfig({
  testDir: 'tests/e2e',
  timeout: 90_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never' }]] : 'list',
  globalSetup: './tests/support/global-setup.mjs',
  use: {
    baseURL: external || `http://127.0.0.1:${port}`,
    trace: 'retain-on-failure',
    acceptDownloads: true,
    // Month headings follow the viewer's own clock; pin it so they are the same everywhere.
    timezoneId: 'UTC',
    locale: 'en-US',
  },
  webServer: external
    ? undefined
    : {
        command: `node tests/support/serve.mjs ${port}`,
        url: `http://127.0.0.1:${port}/index.html`,
        reuseExistingServer: !process.env.CI,
      },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
});

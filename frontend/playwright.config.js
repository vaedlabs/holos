// @ts-check
const path = require('node:path')

const { defineConfig } = require('@playwright/test')

/**
 * Browser tests (P5.5, P5.7): a production build of the app and its own backend, on ports of
 * their own (3100, 8100), so the dev servers on 3000 and 8000 keep running. The backend
 * (backend/tests/e2e/server.py) empties and rebuilds its own database, holos_e2e, on every run,
 * and runs with LLM_MODE=fake: scripted models and search, and no key of any outside service in
 * its process. Playwright's own Chromium (owner, 27 Nov 2026, Part E #80). Run: npm run test:e2e.
 */
const APP = 'http://localhost:3100'
const API = 'http://localhost:8100'
// The two invites the backend makes for this run (git-ignored, read by global-setup.js)
const INVITES = path.join(__dirname, 'tests', 'e2e', '.auth', 'invites.json')
// CI installs the backend into its own Python; a machine runs it in the conda env
const PYTHON = process.env.E2E_PYTHON || 'conda run --no-capture-output -n holos python'

module.exports = defineConfig({
  testDir: './tests/e2e',
  fullyParallel: false,
  workers: 1, // one guest session for all, under the backend's 10 new sessions an hour per IP (C.12)
  retries: 0,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never' }]] : 'list',
  globalSetup: './tests/e2e/global-setup.js',
  use: { baseURL: APP, browserName: 'chromium', trace: 'retain-on-failure' },
  webServer: [
    {
      command: `${PYTHON} -m tests.e2e.server --port 8100 --app-origin ${APP} --invites "${INVITES}"`,
      cwd: path.join(__dirname, '..', 'backend'),
      url: `${API}/ready`,
      reuseExistingServer: false,
      timeout: 120_000,
    },
    {
      command: 'npm run build && npm run start -- -p 3100',
      url: `${APP}/login`,
      env: { NEXT_PUBLIC_API_URL: API, NEXT_DIST_DIR: '.next-e2e' },
      reuseExistingServer: false,
      timeout: 300_000,
    },
  ],
})
